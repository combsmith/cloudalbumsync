// Benchmark companion of `python -m scripts.photokit_bench`; development tooling, never shipped.
import Foundation
import Photos

let usage = """
Usage: cas-photokit-bench <command> [payload.json] [flags]
  permission [--request]    print the Photos permission state; prompts only with --request
  check-library             fail unless every known library setting names a CAS-Bench library
  albums | special-albums   read-only listings
  import | prepare | write | set-hidden <payload.json> --confirm-disposable-library
"""
let confirmFlag = "--confirm-disposable-library"
let libraryPrefix = "CAS-Bench"

enum ExitCode: Int32 {
    // The Python driver treats 2, 3 and 4 as "nothing was attempted".
    case usage = 2, permission = 3, library = 4, failed = 5
}

func fail(_ code: ExitCode, _ message: String) -> Never {
    fputs(message + "\n", stderr)
    exit(code.rawValue)
}

func emit<T: Encodable>(_ value: T) {
    guard var data = try? JSONEncoder().encode(value) else {
        fail(.failed, "Could not encode the output.")
    }
    data.append(0x0A)
    // Unbuffered, so rows printed before a crash still reach the driver.
    FileHandle.standardOutput.write(data)
}

struct Done: Encodable {
    let status = "ok"
}

// MARK: - Library guard

// PhotoKit writes to the System Photo Library, JXA to the library that Photos has open.
let systemLibraryKeys = ["PLSystemLibraryPath", "SystemLibraryPath"]
let openLibraryKeys = ["IPXDefaultLibraryURLBookmark"]
let preferenceFiles = [
    "Library/Containers/com.apple.Photos/Data/Library/Preferences/com.apple.Photos.plist",
    "Library/Containers/com.apple.photolibraryd/Data/Library/Preferences/com.apple.photolibraryd.plist",
    "Library/Preferences/com.apple.photolibraryd.plist",
]

func libraryURL(_ value: Any) -> URL? {
    if let path = value as? String {
        return path.hasPrefix("/") ? URL(fileURLWithPath: path) : nil
    }
    guard let bookmark = value as? Data else {
        return nil
    }
    var isStale = false
    return try? URL(
        resolvingBookmarkData: bookmark,
        options: [.withoutUI, .withoutMounting],
        relativeTo: nil,
        bookmarkDataIsStale: &isStale
    )
}

func isDisposable(_ url: URL) -> Bool {
    // A bench-named link to a real library must not pass, so the resolved name counts too.
    let names = [url.lastPathComponent, url.resolvingSymlinksInPath().lastPathComponent]
    return names.allSatisfy { $0.hasPrefix(libraryPrefix) }
        && FileManager.default.fileExists(atPath: url.path)
}

// Fails closed: every setting that exists must be readable and name a disposable library.
func requireDisposableLibrary() {
    let home = FileManager.default.homeDirectoryForCurrentUser
    var foundSystemLibrary = false
    for file in preferenceFiles {
        let url = home.appendingPathComponent(file)
        let data: Data
        do {
            data = try Data(contentsOf: url)
        } catch CocoaError.fileReadNoSuchFile {
            continue
        } catch {
            fail(.library, "Cannot read \(url.lastPathComponent), so the library is unknown.")
        }
        guard let plist = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil),
              let settings = plist as? [String: Any] else {
            fail(.library, "\(url.lastPathComponent) is damaged, so the library is unknown.")
        }
        for key in systemLibraryKeys + openLibraryKeys {
            guard let value = settings[key] else {
                continue
            }
            guard let library = libraryURL(value) else {
                fail(.library, "The setting \(key) cannot be resolved, so the library is unknown.")
            }
            guard isDisposable(library) else {
                fail(.library, "\(library.lastPathComponent) is not an existing \(libraryPrefix) library.")
            }
            foundSystemLibrary = foundSystemLibrary || systemLibraryKeys.contains(key)
        }
    }
    guard foundSystemLibrary else {
        fail(.library, "The System Photo Library could not be determined.")
    }
}

// MARK: - Permission

func permissionName(_ status: PHAuthorizationStatus) -> String {
    switch status {
    case .notDetermined: return "not_determined"
    case .restricted: return "restricted"
    case .denied: return "denied"
    case .authorized: return "authorized"
    case .limited: return "limited"
    @unknown default: return "unknown"
    }
}

func printPermission(request: Bool) {
    if request && PHPhotoLibrary.authorizationStatus(for: .readWrite) == .notDetermined {
        let semaphore = DispatchSemaphore(value: 0)
        PHPhotoLibrary.requestAuthorization(for: .readWrite) { _ in semaphore.signal() }
        semaphore.wait()
    }
    emit(["status": permissionName(PHPhotoLibrary.authorizationStatus(for: .readWrite))])
}

// Never prompts, because a prompt would block an unattended run.
func requirePermission() {
    let status = PHPhotoLibrary.authorizationStatus(for: .readWrite)
    guard status == .authorized else {
        fail(.permission, "Photos access is \(permissionName(status)); run `permission --request`.")
    }
}

// MARK: - Changes

func errorType(_ error: Error) -> String {
    let nsError = error as NSError
    return "\(nsError.domain):\(nsError.code)"
}

func milliseconds(since started: UInt64) -> Double {
    Double(DispatchTime.now().uptimeNanoseconds - started) / 1_000_000
}

struct Commit {
    let error: String?
    let ms: Double
}

// The only place that changes the library. The guard is not part of the measured time.
func performGuarded(_ changes: @escaping () -> Void) -> Commit {
    requireDisposableLibrary()
    let started = DispatchTime.now().uptimeNanoseconds
    do {
        try PHPhotoLibrary.shared().performChangesAndWait(changes)
        return Commit(error: nil, ms: milliseconds(since: started))
    } catch {
        return Commit(error: errorType(error), ms: milliseconds(since: started))
    }
}

func chunked<T>(_ items: [T], _ size: Int) -> [[T]] {
    stride(from: 0, to: items.count, by: max(1, size)).map {
        Array(items[$0..<min($0 + max(1, size), items.count)])
    }
}

func fetchAssets(_ ids: [String], includeHidden: Bool) -> [String: PHAsset] {
    let options = PHFetchOptions()
    options.includeHiddenAssets = includeHidden
    var assets: [String: PHAsset] = [:]
    PHAsset.fetchAssets(withLocalIdentifiers: ids, options: options).enumerateObjects { asset, _, _ in
        assets[asset.localIdentifier] = asset
    }
    return assets
}

func collections(_ result: PHFetchResult<PHAssetCollection>) -> [PHAssetCollection] {
    var found: [PHAssetCollection] = []
    result.enumerateObjects { collection, _, _ in found.append(collection) }
    return found
}

// MARK: - Import and preparation

struct ImportPayload: Decodable {
    let files: [String]
}

struct ImportRow: Encodable {
    let index: Int
    let status: String
    let asset_id: String?
    let error: String?
}

final class PlaceholderBox {
    var ids: [Int: String] = [:]
}

func importImages(_ payload: ImportPayload) {
    for chunk in chunked(Array(payload.files.enumerated()), 50) {
        let created = PlaceholderBox()
        let error = performGuarded {
            for (index, file) in chunk {
                let url = URL(fileURLWithPath: file)
                let request = PHAssetChangeRequest.creationRequestForAssetFromImage(atFileURL: url)
                created.ids[index] = request?.placeholderForCreatedAsset?.localIdentifier
            }
        }.error
        for (index, _) in chunk {
            let id = error == nil ? created.ids[index] : nil
            emit(ImportRow(
                index: index,
                status: id == nil ? "error" : "ok",
                asset_id: id,
                error: id == nil ? (error ?? "no_asset_created") : nil
            ))
        }
    }
}

struct PreparePayload: Decodable {
    let asset_ids: [String]
    let album_prefix: String
}

// Checks everything first, so a wrong starting state stops the run before any change.
func prepare(_ payload: PreparePayload) {
    let assets = fetchAssets(payload.asset_ids, includeHidden: false)
    guard assets.count == payload.asset_ids.count else {
        fail(.failed, "Found \(assets.count) of \(payload.asset_ids.count) benchmark assets.")
    }
    let albums = collections(PHAssetCollection.fetchAssetCollections(with: .album, subtype: .any, options: nil))
    guard !albums.contains(where: { ($0.localizedTitle ?? "").hasPrefix(payload.album_prefix) }) else {
        fail(.failed, "Albums of this variant already exist.")
    }
    let favorites = assets.values.filter { $0.isFavorite }
    guard favorites.allSatisfy({ $0.canPerform(.properties) }) else {
        fail(.failed, "A benchmark asset does not allow changes.")
    }
    for chunk in chunked(favorites, 500) {
        let error = performGuarded {
            for asset in chunk {
                PHAssetChangeRequest(for: asset).isFavorite = false
            }
        }.error
        if let error = error {
            fail(.failed, "Could not reset favorites: \(error)")
        }
    }
    emit(Done())
}

struct HiddenPayload: Decodable {
    let asset_id: String
    let hidden: Bool
}

func setHidden(_ payload: HiddenPayload) {
    guard let asset = fetchAssets([payload.asset_id], includeHidden: true)[payload.asset_id],
          asset.canPerform(.properties) else {
        fail(.failed, "The asset is missing or does not allow changes.")
    }
    if let error = performGuarded({ PHAssetChangeRequest(for: asset).isHidden = payload.hidden }).error {
        fail(.failed, "Could not change the hidden state: \(error)")
    }
    emit(Done())
}

// MARK: - Measured writes

enum WriteKind: String, Decodable {
    case create_album, add_to_album, favorite
}

struct WriteOperation: Decodable {
    let asset_id: String
    let album_title: String
    let album_id: String
}

struct WritePayload: Decodable {
    let kind: WriteKind
    let per_transaction: Int
    let include_hidden: Bool
    let ops: [WriteOperation]
}

struct WriteRow: Encodable {
    let index: Int
    let status: String
    let ms: Double?
    let error: String?
}

// A change that an object does not allow raises an Objective-C exception that Swift cannot
// catch, so every object is checked with `canPerform` before it is used.
enum AlbumLookup {
    case found(PHAssetCollection)
    case refused(String)
}

func lookUpAlbum(_ op: WriteOperation) -> AlbumLookup {
    let matches: [PHAssetCollection]
    if op.album_id.isEmpty {
        let options = PHFetchOptions()
        options.predicate = NSPredicate(format: "localizedTitle == %@", op.album_title)
        matches = collections(PHAssetCollection.fetchAssetCollections(with: .album, subtype: .any, options: options))
    } else {
        matches = collections(PHAssetCollection.fetchAssetCollections(withLocalIdentifiers: [op.album_id], options: nil))
    }
    guard let album = matches.first else {
        return .refused("album_not_found")
    }
    guard matches.count == 1 else {
        return .refused("album_title_ambiguous")
    }
    return album.canPerform(.addContent) ? .found(album) : .refused("album_not_editable")
}

struct Transaction {
    var changes: [() -> Void] = []
    var accepted: [Int] = []
    var refused: [(index: Int, error: String)] = []
}

func planAdditions(_ ready: [(index: Int, op: WriteOperation, asset: PHAsset)], into plan: inout Transaction) {
    // One lookup and one change request per album in a transaction, like the JXA batch cache.
    var lookups: [String: AlbumLookup] = [:]
    var additions: [String: [PHAsset]] = [:]
    for (index, op, asset) in ready {
        let key = op.album_id + "|" + op.album_title
        let lookup = lookups[key] ?? lookUpAlbum(op)
        lookups[key] = lookup
        switch lookup {
        case .refused(let error):
            plan.refused.append((index, error))
        case .found:
            additions[key, default: []].append(asset)
            plan.accepted.append(index)
        }
    }
    for (key, assets) in additions {
        guard case .found(let album)? = lookups[key] else {
            continue
        }
        plan.changes.append {
            PHAssetCollectionChangeRequest(for: album)?.addAssets(assets as NSArray)
        }
    }
}

func planTransaction(_ chunk: [(offset: Int, element: WriteOperation)], _ payload: WritePayload) -> Transaction {
    let assets = fetchAssets(chunk.map { $0.element.asset_id }, includeHidden: payload.include_hidden)
    var plan = Transaction()
    var ready: [(index: Int, op: WriteOperation, asset: PHAsset)] = []
    for (index, op) in chunk {
        guard let asset = assets[op.asset_id] else {
            plan.refused.append((index, "asset_not_found"))
            continue
        }
        guard payload.kind != .favorite || asset.canPerform(.properties) else {
            plan.refused.append((index, "asset_not_editable"))
            continue
        }
        ready.append((index, op, asset))
    }
    if payload.kind == .add_to_album {
        planAdditions(ready, into: &plan)
        return plan
    }
    for (index, op, asset) in ready {
        plan.accepted.append(index)
        if payload.kind == .favorite {
            plan.changes.append { PHAssetChangeRequest(for: asset).isFavorite = true }
        } else {
            plan.changes.append {
                PHAssetCollectionChangeRequest
                    .creationRequestForAssetCollection(withTitle: op.album_title)
                    .addAssets([asset] as NSArray)
            }
        }
    }
    return plan
}

// The measured time covers lookups, checks and the commit, as `elapsed_ms` does for JXA.
func write(_ payload: WritePayload) {
    for chunk in chunked(Array(payload.ops.enumerated()), payload.per_transaction) {
        let started = DispatchTime.now().uptimeNanoseconds
        let plan = planTransaction(chunk, payload)
        let changes = plan.changes
        let planned = milliseconds(since: started)
        let commit = changes.isEmpty ? nil : performGuarded { changes.forEach { $0() } }
        let error = commit?.error
        for (index, reason) in plan.refused {
            emit(WriteRow(index: index, status: "error", ms: nil, error: reason))
        }
        for index in plan.accepted {
            // A transaction commits completely or not at all.
            let ms = (planned + (commit?.ms ?? 0)) / Double(plan.accepted.count)
            emit(WriteRow(index: index, status: error == nil ? "ok" : "error", ms: error == nil ? ms : nil, error: error))
        }
    }
}

// MARK: - Listings

struct AlbumRow: Encodable {
    let id: String
    let title: String
    let in_folder: Bool
    let kind: String
}

func albumRow(_ album: PHAssetCollection, kind: String) -> AlbumRow {
    let parents = PHCollectionList.fetchCollectionListsContaining(album, options: nil)
    return AlbumRow(
        id: album.localIdentifier,
        title: album.localizedTitle ?? "",
        in_folder: parents.count > 0,
        kind: kind
    )
}

func fetchAlbums(_ type: PHAssetCollectionType, _ subtype: PHAssetCollectionSubtype) -> [PHAssetCollection] {
    collections(PHAssetCollection.fetchAssetCollections(with: type, subtype: subtype, options: nil))
}

func listAlbums() {
    let albums = fetchAlbums(.album, .any).map { album in
        albumRow(album, kind: album.assetCollectionSubtype == .albumCloudShared ? "shared" : "album")
    }
    let smart = fetchAlbums(.smartAlbum, .smartAlbumGeneric).map { albumRow($0, kind: "smart") }
    emit(albums + smart)
}

struct SpecialAlbums: Encodable {
    let smart: AlbumRow?
    let shared: AlbumRow?

    // Written out because the default encoding drops the keys of missing albums.
    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(smart, forKey: .smart)
        try container.encode(shared, forKey: .shared)
    }

    enum CodingKeys: String, CodingKey {
        case smart, shared
    }
}

func listSpecialAlbums() {
    // The built-in Favorites album stands in when the user has made no smart album.
    let smart = fetchAlbums(.smartAlbum, .smartAlbumGeneric).first
        ?? fetchAlbums(.smartAlbum, .smartAlbumFavorites).first
    emit(SpecialAlbums(
        smart: smart.map { albumRow($0, kind: "smart") },
        shared: fetchAlbums(.album, .albumCloudShared).first.map { albumRow($0, kind: "shared") }
    ))
}

// MARK: - Commands

func readPayload<T: Decodable>(_ arguments: [String]) -> T {
    guard arguments.count == 3, arguments[2] == confirmFlag else {
        fail(.usage, usage)
    }
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: arguments[1])),
          let payload = try? JSONDecoder().decode(T.self, from: data) else {
        fail(.usage, "Could not read the payload file.")
    }
    requireDisposableLibrary()
    requirePermission()
    return payload
}

let arguments = Array(CommandLine.arguments.dropFirst())
switch arguments.first {
case "permission" where arguments.count == 1:
    printPermission(request: false)
case "permission" where arguments.dropFirst() == ["--request"]:
    printPermission(request: true)
case "check-library" where arguments.count == 1:
    requireDisposableLibrary()
    emit(Done())
case "albums" where arguments.count == 1:
    requirePermission()
    listAlbums()
case "special-albums" where arguments.count == 1:
    requirePermission()
    listSpecialAlbums()
case "import":
    importImages(readPayload(arguments))
case "prepare":
    prepare(readPayload(arguments))
case "set-hidden":
    setHidden(readPayload(arguments))
case "write":
    write(readPayload(arguments))
default:
    fail(.usage, usage)
}
