import AppKit
import Combine
import Foundation
import SwiftUI

// Native menu bar app for CloudAlbumSync. `cas menubar install` compiles it on the user's Mac.
// It only starts the `cas` program named in Contents/Resources/cas-bin.txt, always with a fixed
// argument list and never through a shell, and reads the JSON of `cas status --all --json`.
// `--self-test <status-json-path>` decodes a saved status without opening the menu.

let statusArguments = ["status", "--all", "--json"]
let statusTimeoutSeconds = 15.0
let refreshIntervalSeconds: UInt64 = 60

// MARK: - Status JSON

struct LayerStatus: Codable {
    let layer: String
    let status: String
    let summary: String
}

struct PauseDetails: Codable {
    let pausedUntil: String?
    let reason: String?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case pausedUntil = "paused_until"
        case reason, error
    }
}

struct StatusChecks: Codable {
    let pause: PauseDetails?
}

/// One configuration. A profile that `cas` could not read has only `overall` and `error`.
struct ConfigurationStatus: Codable {
    let overall: String
    let layers: [LayerStatus]?
    let checks: StatusChecks?
    let error: String?
}

/// Output of `cas status --json` (`layers`) or `cas status --all --json` (`profiles`).
struct StatusPayload: Codable {
    let overall: String
    let layers: [LayerStatus]?
    let checks: StatusChecks?
    let profiles: [String: ConfigurationStatus]?
}

// MARK: - View model

struct ProfileSummary: Identifiable {
    let name: String
    let overall: String
    let layers: [LayerStatus]
    let pause: PauseDetails?
    let error: String?

    var id: String { name }

    /// An unreadable pause file holds nothing, so only a saved end time counts.
    var pausedUntil: String? { pause?.pausedUntil }
}

struct StatusSummary {
    static let defaultName = "default"

    let overall: String
    let profiles: [ProfileSummary]

    init(json: Data) throws {
        let payload = try JSONDecoder().decode(StatusPayload.self, from: json)
        overall = payload.overall
        if let configurations = payload.profiles {
            profiles = configurations.map { name, status in
                ProfileSummary(
                    name: name, overall: status.overall, layers: status.layers ?? [],
                    pause: status.checks?.pause, error: status.error)
            }.sorted { Self.sortKey($0) < Self.sortKey($1) }
        } else if let layers = payload.layers {
            profiles = [
                ProfileSummary(
                    name: Self.defaultName, overall: payload.overall, layers: layers,
                    pause: payload.checks?.pause, error: nil)
            ]
        } else {
            throw DecodingError.dataCorrupted(
                .init(codingPath: [], debugDescription: "neither layers nor profiles found"))
        }
    }

    /// The default configuration comes first, as in `cas status --all`.
    private static func sortKey(_ profile: ProfileSummary) -> (Int, String) {
        (profile.name == defaultName ? 0 : 1, profile.name)
    }

    var defaultProfile: ProfileSummary? { profiles.first { $0.name == Self.defaultName } }

    var layerCount: Int { profiles.reduce(0) { $0 + $1.layers.count } }

    /// A warning is more important than a pause, so the pause symbol needs a healthy status.
    var symbol: String {
        switch overall {
        case "ok":
            let isPaused = profiles.contains { $0.pausedUntil != nil }
            return isPaused ? "pause.circle" : "checkmark.icloud"
        case "warn":
            return "exclamationmark.icloud"
        default:
            return StatusSummary.errorSymbol
        }
    }

    static let errorSymbol = "xmark.icloud"
}

// MARK: - Running cas

struct CasError: Error {
    let message: String
}

enum CasAction: CaseIterable {
    case flush, pauseFourHours, pauseIndefinitely, resume, dashboard

    var title: String {
        switch self {
        case .flush: return "Flush Now"
        case .pauseFourHours: return "Pause 4 Hours"
        case .pauseIndefinitely: return "Pause Indefinitely"
        case .resume: return "Resume"
        case .dashboard: return "Open Dashboard"
        }
    }

    var arguments: [String] {
        switch self {
        case .flush: return ["launchd", "run-flush"]
        case .pauseFourHours: return ["pause", "--hours", "4"]
        case .pauseIndefinitely: return ["pause", "--indefinite"]
        case .resume: return ["resume"]
        case .dashboard: return ["dashboard"]
        }
    }

    /// Without its LaunchAgent, `run-flush` flushes directly, which can take hours.
    var timeoutSeconds: Double? {
        switch self {
        case .flush: return nil
        case .dashboard: return 60
        case .pauseFourHours, .pauseIndefinitely, .resume: return 15
        }
    }

    var changesPause: Bool {
        switch self {
        case .pauseFourHours, .pauseIndefinitely, .resume: return true
        case .flush, .dashboard: return false
        }
    }
}

/// Reads a pipe to its end on another thread, so that a full pipe never blocks the program.
final class PipeReader: @unchecked Sendable {
    private let handle: FileHandle
    private let finished = DispatchSemaphore(value: 0)
    private var data = Data()

    init(_ handle: FileHandle) {
        self.handle = handle
    }

    func start() {
        DispatchQueue.global(qos: .userInitiated).async {
            self.data = self.handle.readDataToEndOfFile()
            self.finished.signal()
        }
    }

    /// Returns nil when the pipe is still open at the deadline.
    func result(deadline: DispatchTime) -> Data? {
        finished.wait(timeout: deadline) == .success ? data : nil
    }
}

enum CasRunner {
    static func programURL() throws -> URL {
        guard let file = Bundle.main.url(forResource: "cas-bin", withExtension: "txt"),
            let text = try? String(contentsOf: file, encoding: .utf8)
        else {
            throw CasError(message: "cas-bin.txt is missing. Run `cas menubar install` again.")
        }
        let path = text.trimmingCharacters(in: .newlines)
        guard path.hasPrefix("/"), FileManager.default.isExecutableFile(atPath: path) else {
            throw CasError(message: "`cas` was not found. Run `cas menubar install` again.")
        }
        return URL(fileURLWithPath: path)
    }

    /// Runs `cas` on a background thread and returns its output.
    static func run(_ arguments: [String], timeout: Double?) async -> Result<Data, CasError> {
        await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(returning: runBlocking(arguments, timeout: timeout))
            }
        }
    }

    static func runBlocking(_ arguments: [String], timeout: Double?) -> Result<Data, CasError> {
        do {
            return .success(try execute(programURL(), arguments, timeout: timeout))
        } catch let error as CasError {
            return .failure(error)
        } catch {
            return .failure(CasError(message: "`cas` could not be started."))
        }
    }

    static func execute(_ program: URL, _ arguments: [String], timeout: Double?) throws -> Data {
        let process = Process()
        process.executableURL = program
        process.arguments = arguments
        process.environment = environment()
        process.standardInput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        let pipe = Pipe()
        process.standardOutput = pipe
        let exited = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in exited.signal() }
        try process.run()

        let reader = PipeReader(pipe.fileHandleForReading)
        reader.start()
        let deadline = timeout.map { DispatchTime.now() + $0 } ?? .distantFuture
        let command = "`cas " + arguments.joined(separator: " ") + "`"
        guard let output = reader.result(deadline: deadline),
            exited.wait(timeout: deadline) == .success
        else {
            process.terminate()
            if exited.wait(timeout: .now() + 2) == .timedOut {
                kill(process.processIdentifier, SIGKILL)
            }
            throw CasError(message: "\(command) took too long and was stopped.")
        }
        guard process.terminationStatus == 0 else {
            throw CasError(message: "\(command) failed. Run it in Terminal to see why.")
        }
        return output
    }

    /// Login items get a short PATH; `cas` also looks for tools in the Homebrew folders.
    private static func environment() -> [String: String] {
        var values = ProcessInfo.processInfo.environment
        values["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
        return values
    }
}

// MARK: - App state

@MainActor
final class StatusModel: ObservableObject {
    @Published private(set) var summary: StatusSummary?
    @Published private(set) var statusError: String?
    @Published private(set) var actionError: String?
    @Published private(set) var runningActions: Set<CasAction> = []

    private var isRefreshing = false
    private var needsRefresh = false

    init() {
        Task { [weak self] in
            while let model = self {
                model.refresh()
                try? await Task.sleep(nanoseconds: refreshIntervalSeconds * 1_000_000_000)
            }
        }
    }

    var symbol: String {
        if let summary { return summary.symbol }
        return statusError == nil ? "icloud" : StatusSummary.errorSymbol
    }

    var headline: String {
        if let summary { return "CloudAlbumSync: \(summary.overall.uppercased())" }
        return statusError == nil ? "CloudAlbumSync: checking…" : "CloudAlbumSync: ERROR"
    }

    /// Reads the status again; a request during a running check starts another one after it.
    func refresh() {
        guard !isRefreshing else {
            needsRefresh = true
            return
        }
        isRefreshing = true
        Task {
            repeat {
                needsRefresh = false
                show(await CasRunner.run(statusArguments, timeout: statusTimeoutSeconds))
            } while needsRefresh
            isRefreshing = false
        }
    }

    private func show(_ result: Result<Data, CasError>) {
        switch result {
        case .success(let json):
            summary = try? StatusSummary(json: json)
            statusError = summary == nil ? "`cas status` returned an unknown format." : nil
        case .failure(let error):
            summary = nil
            statusError = error.message
        }
    }

    func perform(_ action: CasAction) {
        if action.changesPause && runningActions.contains(where: \.changesPause) { return }
        guard runningActions.insert(action).inserted else { return }
        actionError = nil
        Task {
            let result = await CasRunner.run(action.arguments, timeout: action.timeoutSeconds)
            if case .failure(let error) = result { actionError = error.message }
            runningActions.remove(action)
            refresh()
        }
    }

    /// The actions change only the default configuration. An unknown status disables nothing.
    func isEnabled(_ action: CasAction) -> Bool {
        if runningActions.contains(action) { return false }
        if action.changesPause && runningActions.contains(where: \.changesPause) { return false }
        guard let summary else { return true }
        guard let profile = summary.defaultProfile else { return false }
        switch action {
        case .flush: return profile.pausedUntil == nil
        case .resume: return profile.pause != nil
        case .pauseFourHours, .pauseIndefinitely, .dashboard: return true
        }
    }
}

// MARK: - Menu

// `Text(verbatim:)` keeps text from `cas` from being read as Markdown.
@MainActor
struct ProfileSection: View {
    let profile: ProfileSummary

    var body: some View {
        Section {
            if let until = profile.pausedUntil {
                Text(verbatim: "Paused until \(until == "indefinite" ? "resumed" : until)")
            }
            if let error = profile.error {
                Text(verbatim: error)
            }
            ForEach(profile.layers, id: \.layer) { layer in
                Text(
                    verbatim: "[\(layer.status.uppercased())] \(layer.layer.capitalized): "
                        + layer.summary)
            }
        } header: {
            Text(verbatim: "\(profile.name): \(profile.overall.uppercased())")
        }
    }
}

@MainActor
struct StatusMenu: View {
    @ObservedObject var model: StatusModel

    var body: some View {
        Text(verbatim: model.headline)
        if let error = model.statusError {
            Text(verbatim: error)
        }
        ForEach(model.summary?.profiles ?? []) { profile in
            ProfileSection(profile: profile)
        }
        Divider()
        ForEach(CasAction.allCases, id: \.self) { action in
            Button(action.title) { model.perform(action) }
                .disabled(!model.isEnabled(action))
        }
        if let error = model.actionError {
            Text(verbatim: error)
        }
        Divider()
        Button("Refresh Status") { model.refresh() }
        Button("Quit") { NSApplication.shared.terminate(nil) }
    }
}

@MainActor
struct CloudAlbumSyncApp: App {
    @StateObject private var model = StatusModel()

    var body: some Scene {
        MenuBarExtra {
            StatusMenu(model: model)
        } label: {
            Image(systemName: model.symbol)
                .accessibilityLabel(Text(verbatim: model.headline))
        }
        .menuBarExtraStyle(.menu)
    }
}

// MARK: - Self-test

struct SelfTestResult: Codable {
    let ok: Bool
    let overall: String
    let symbol: String
    let layerCount: Int
    let profileCount: Int

    enum CodingKeys: String, CodingKey {
        case ok, overall, symbol
        case layerCount = "layer_count"
        case profileCount = "profile_count"
    }
}

func selfTest(path: String) -> Int32 {
    do {
        let summary = try StatusSummary(json: Data(contentsOf: URL(fileURLWithPath: path)))
        let result = SelfTestResult(
            ok: true, overall: summary.overall, symbol: summary.symbol,
            layerCount: summary.layerCount, profileCount: summary.profiles.count)
        FileHandle.standardOutput.write(try JSONEncoder().encode(result) + Data("\n".utf8))
        return EXIT_SUCCESS
    } catch {
        FileHandle.standardError.write(Data("self-test failed: \(error)\n".utf8))
        return EXIT_FAILURE
    }
}

@main
enum Launcher {
    @MainActor
    static func main() {
        let arguments = CommandLine.arguments.dropFirst()
        guard arguments.first == "--self-test" else {
            CloudAlbumSyncApp.main()
            return
        }
        guard arguments.count == 2, let path = arguments.last else {
            FileHandle.standardError.write(Data("usage: --self-test <status-json-path>\n".utf8))
            exit(EXIT_FAILURE)
        }
        exit(selfTest(path: path))
    }
}
