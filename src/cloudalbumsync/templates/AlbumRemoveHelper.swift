import Foundation
import Photos

struct RemovalRequest: Decodable {
    let uuid: String
    let album_title: String
    let album_id: String?
    let leaf_title: String?
}

struct Payload: Decodable {
    let ledger_path: String
    let managed_album_prefixes: [String]
    let protected_albums: [String]
    let removals: [RemovalRequest]
}

struct LedgerRow: Decodable {
    let uuid: String
    let status: String
    let albums_added: [String]?
}

struct RemovedPair: Encodable {
    let uuid: String
    let album_title: String
}

struct RemovalFailure: Encodable {
    let uuid: String
    let album_title: String
    let reason: String
}

struct RemovalOutput: Encodable {
    let removed_count: Int
    let skipped_count: Int
    let removed: [RemovedPair]
    let failures: [RemovalFailure]
}

func loadProvenance(path: String) -> Set<String> {
    guard let content = try? String(contentsOfFile: path, encoding: .utf8) else {
        return []
    }
    let decoder = JSONDecoder()
    var allowed = Set<String>()
    for line in content.split(separator: "\n") {
        guard let data = line.data(using: .utf8),
              let row = try? decoder.decode(LedgerRow.self, from: data),
              row.status == "pending_sqlite_visibility" || row.status == "confirmed_in_sqlite" else {
            continue
        }
        for album in row.albums_added ?? [] {
            allowed.insert("\(row.uuid.uppercased())|\(album)")
        }
    }
    return allowed
}

func isManagedAlbum(_ name: String, prefixes: [String], protected: Set<String>) -> Bool {
    if name.isEmpty || protected.contains(name) {
        return false
    }
    return prefixes.contains { name.hasPrefix($0) }
}

// Mirrors `ProvenanceLedger.is_managed_folder_album`: guard every parent path and the leaf title.
func isManagedFolderAlbum(_ name: String, leaf: String, prefixes: [String], protected: Set<String>) -> Bool {
    // Split on scalars so a combining mark after a slash cannot hide a path separator.
    let segments = name.unicodeScalars
        .split(separator: "/", omittingEmptySubsequences: false)
        .map { String($0) }
    guard segments.count > 1, !segments.contains(""), segments.last == leaf, !protected.contains(leaf) else {
        return false
    }
    for depth in 1..<segments.count where protected.contains(segments.prefix(depth).joined(separator: "/")) {
        return false
    }
    return isManagedAlbum(name, prefixes: prefixes, protected: protected)
}

func isRemovableAlbum(_ request: RemovalRequest, prefixes: [String], protected: Set<String>) -> Bool {
    guard let leaf = request.leaf_title else {
        return isManagedAlbum(request.album_title, prefixes: prefixes, protected: protected)
    }
    return isManagedFolderAlbum(request.album_title, leaf: leaf, prefixes: prefixes, protected: protected)
}

func fetchEditableRegularAlbum(id: String?, title: String, leaf: String?) -> PHAssetCollection? {
    if let albumId = id, !albumId.isEmpty {
        // The recorded album identity is authoritative; never fall back to a title match.
        let byId = PHAssetCollection.fetchAssetCollections(withLocalIdentifiers: [albumId], options: nil)
        if let collection = byId.firstObject,
           collection.assetCollectionType == .album,
           collection.assetCollectionSubtype == .albumRegular,
           // A reused flat album keeps the full name; a nested album carries the leaf title.
           collection.localizedTitle == title || (leaf != nil && collection.localizedTitle == leaf),
           collection.canPerform(.removeContent) {
            return collection
        }
        return nil
    }
    // A leaf title is ambiguous across folders, so it is never looked up by title.
    guard leaf == nil else {
        return nil
    }
    let options = PHFetchOptions()
    options.predicate = NSPredicate(format: "localizedTitle == %@", title)
    let byTitle = PHAssetCollection.fetchAssetCollections(with: .album, subtype: .albumRegular, options: options)
    guard byTitle.count == 1,
          let collection = byTitle.firstObject,
          collection.canPerform(.removeContent) else {
        return nil
    }
    return collection
}

guard CommandLine.arguments.count == 2 else {
    fputs("Usage: cas-album-remove <request.json>\n", stderr)
    exit(2)
}

let reqURL = URL(fileURLWithPath: CommandLine.arguments[1])
guard let reqData = try? Data(contentsOf: reqURL),
      let payload = try? JSONDecoder().decode(Payload.self, from: reqData) else {
    fputs("Failed to decode removal request JSON.\n", stderr)
    exit(2)
}

let semaphore = DispatchSemaphore(value: 0)
var authStatus = PHPhotoLibrary.authorizationStatus(for: .readWrite)
if authStatus == .notDetermined {
    PHPhotoLibrary.requestAuthorization(for: .readWrite) { status in
        authStatus = status
        semaphore.signal()
    }
    semaphore.wait()
}
guard authStatus == .authorized else {
    fputs("Photos library readWrite authorization not granted.\n", stderr)
    exit(3)
}

let provenance = loadProvenance(path: payload.ledger_path)
let protectedSet = Set(payload.protected_albums)
var removedCount = 0
var skippedCount = 0
var removedPairs: [RemovedPair] = []
var failures: [RemovalFailure] = []

for req in payload.removals {
    let normalizedUUID = req.uuid.uppercased()
    let key = "\(normalizedUUID)|\(req.album_title)"
    guard isRemovableAlbum(req, prefixes: payload.managed_album_prefixes, protected: protectedSet) else {
        skippedCount += 1
        failures.append(RemovalFailure(uuid: normalizedUUID, album_title: req.album_title, reason: "unmanaged_or_protected"))
        continue
    }
    guard provenance.contains(key) else {
        skippedCount += 1
        failures.append(RemovalFailure(uuid: normalizedUUID, album_title: req.album_title, reason: "missing_provenance"))
        continue
    }
    guard let collection = fetchEditableRegularAlbum(id: req.album_id, title: req.album_title, leaf: req.leaf_title) else {
        skippedCount += 1
        failures.append(RemovalFailure(uuid: normalizedUUID, album_title: req.album_title, reason: "album_not_found_or_read_only"))
        continue
    }
    let localId = "\(normalizedUUID)/L0/001"
    let assets = PHAsset.fetchAssets(withLocalIdentifiers: [localId], options: nil)
    guard assets.count > 0 else {
        skippedCount += 1
        failures.append(RemovalFailure(uuid: normalizedUUID, album_title: req.album_title, reason: "asset_not_found"))
        continue
    }
    var changed = false
    do {
        try PHPhotoLibrary.shared().performChangesAndWait {
            if let changeReq = PHAssetCollectionChangeRequest(for: collection) {
                changeReq.removeAssets(assets)
                changed = true
            }
        }
        if changed {
            removedCount += 1
            removedPairs.append(RemovedPair(uuid: normalizedUUID, album_title: req.album_title))
        } else {
            skippedCount += 1
            failures.append(RemovalFailure(uuid: normalizedUUID, album_title: req.album_title, reason: "change_request_unavailable"))
        }
    } catch {
        skippedCount += 1
        failures.append(RemovalFailure(uuid: normalizedUUID, album_title: req.album_title, reason: "perform_changes_failed: \(error.localizedDescription)"))
    }
}

let output = RemovalOutput(
    removed_count: removedCount,
    skipped_count: skippedCount,
    removed: removedPairs,
    failures: failures
)
if let outData = try? JSONEncoder().encode(output),
   let outText = String(data: outData, encoding: .utf8) {
    print(outText)
}
