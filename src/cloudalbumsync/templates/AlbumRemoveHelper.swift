import Foundation
import Photos

struct RemovalRequest: Decodable {
    let uuid: String
    let album_title: String
    let album_id: String?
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

struct RemovalOutput: Encodable {
    let removed_count: Int
    let skipped_count: Int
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

func fetchEditableRegularAlbum(id: String?, title: String) -> PHAssetCollection? {
    if let albumId = id, !albumId.isEmpty {
        // The recorded album identity is authoritative; never fall back to a title match.
        let byId = PHAssetCollection.fetchAssetCollections(withLocalIdentifiers: [albumId], options: nil)
        if let collection = byId.firstObject,
           collection.assetCollectionType == .album,
           collection.assetCollectionSubtype == .albumRegular,
           collection.localizedTitle == title,
           collection.canPerform(.removeContent) {
            return collection
        }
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

for req in payload.removals {
    let key = "\(req.uuid.uppercased())|\(req.album_title)"
    guard isManagedAlbum(req.album_title, prefixes: payload.managed_album_prefixes, protected: protectedSet),
          provenance.contains(key),
          let collection = fetchEditableRegularAlbum(id: req.album_id, title: req.album_title) else {
        skippedCount += 1
        continue
    }
    let localId = "\(req.uuid.uppercased())/L0/001"
    let assets = PHAsset.fetchAssets(withLocalIdentifiers: [localId], options: nil)
    guard assets.count > 0 else {
        skippedCount += 1
        continue
    }
    do {
        try PHPhotoLibrary.shared().performChangesAndWait {
            if let changeReq = PHAssetCollectionChangeRequest(for: collection) {
                changeReq.removeAssets(assets)
            }
        }
        removedCount += 1
    } catch {
        skippedCount += 1
    }
}

let output = RemovalOutput(removed_count: removedCount, skipped_count: skippedCount)
if let outData = try? JSONEncoder().encode(output),
   let outText = String(data: outData, encoding: .utf8) {
    print(outText)
}
