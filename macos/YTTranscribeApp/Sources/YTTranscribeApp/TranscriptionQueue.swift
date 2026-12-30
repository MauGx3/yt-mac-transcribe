// [AI-GENERATED] Claude Code agent; pending human review.
import Foundation
import Observation

/// One video in a playlist, as listed by `ytt --list-playlist`.
struct PlaylistEntry: Equatable {
    let url: String
    let title: String
}

/// One video waiting in, running in, or finished by the queue.
struct QueueItem: Codable, Identifiable, Equatable {
    enum Status: String, Codable {
        case queued, running, done, failed, cancelled
    }

    var id: UUID = UUID()
    var url: String
    /// Known once the playlist was listed or the video finished.
    var title: String?
    var origin: RunKind
    var status: Status = .queued
    /// Full `ytt` error output for a failed item.
    var errorMessage: String?
    var files: [URL] = []
    /// The Library entry created when the item finished.
    var recordID: UUID?

    var displayTitle: String {
        if let title, !title.isEmpty { return title }
        return url
    }

    /// The last line of the error, which is usually the useful one.
    var errorSummary: String? {
        errorMessage?
            .split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .last { !$0.isEmpty }
    }

    /// Items that can go back in line.
    var canRetry: Bool { status == .failed || status == .cancelled }
}

/// Transcribes videos one after another, each with its own `ytt` run, so
/// every video gets its own status, cancel and retry, and lands in the
/// Library as soon as it is done.
///
/// Unfinished items are saved to `queue.json` next to the Library. After a
/// relaunch they wait until the person presses Resume.
@MainActor
@Observable
final class TranscriptionQueue {
    private(set) var items: [QueueItem] = []
    /// True while the queue is working through its items.
    private(set) var isRunning = false
    /// Playlist URLs being listed right now.
    private(set) var expanding: [String] = []
    /// A short message about the last add, such as skipped duplicates.
    private(set) var notice: String?
    /// Settings for the next item; the view model keeps this current.
    var settings: AppSettings

    private let runner: any TranscriptionRunning
    private let library: LibraryStore?
    private let fileURL: URL?
    /// Pause between videos so YouTube does not throttle (`ytt --delay`).
    private let delayNanoseconds: UInt64
    private var loopTask: Task<Void, Never>?
    private var currentTask: Task<TranscriptFiles, Error>?
    private var cancelledItemID: UUID?
    private var stopRequested = false

    /// `fileURL == nil` keeps the queue in memory only (tests and previews).
    init(
        settings: AppSettings,
        runner: any TranscriptionRunning,
        library: LibraryStore?,
        fileURL: URL? = nil,
        delayNanoseconds: UInt64 = 1_000_000_000
    ) {
        self.settings = settings
        self.runner = runner
        self.library = library
        self.fileURL = fileURL
        self.delayNanoseconds = delayNanoseconds
        load()
    }

    /// `queue.json` in the same folder as the Library.
    static func standardFileURL() -> URL {
        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.temporaryDirectory
        let directory = support.appendingPathComponent("YTTranscribe", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory.appendingPathComponent("queue.json")
    }

    // MARK: Counts

    var total: Int { items.count }
    var doneCount: Int { items.filter { $0.status == .done }.count }
    var failedCount: Int { items.filter { $0.status == .failed }.count }
    var waitingCount: Int { items.filter { $0.status == .queued || $0.status == .running }.count }
    var current: QueueItem? { items.first { $0.status == .running } }
    var isEmpty: Bool { items.isEmpty && expanding.isEmpty }

    /// Share of items that are no longer waiting, for the overall bar.
    var fractionComplete: Double {
        guard total > 0 else { return 0 }
        return Double(total - waitingCount) / Double(total)
    }

    // MARK: Adding

    /// Adds videos in order. Playlist links among them are listed first and
    /// replaced by their videos. Links already waiting in the queue are skipped.
    func add(urls: [String], origin: RunKind) async {
        var videos: [String] = []
        for url in urls {
            if Self.isPlaylistURL(url) {
                if !videos.isEmpty {
                    enqueue(videos.map { PlaylistEntry(url: $0, title: "") }, origin: origin)
                    videos.removeAll()
                }
                await addPlaylist(url: url)
            } else {
                videos.append(url)
            }
        }
        if !videos.isEmpty {
            enqueue(videos.map { PlaylistEntry(url: $0, title: "") }, origin: origin)
        }
    }

    /// Lists a playlist and adds one item per video.
    func addPlaylist(url: String) async {
        expanding.append(url)
        defer { expanding.removeAll { $0 == url } }
        do {
            let entries = try await runner.playlistEntries(url: url, settings: settings)
            guard !entries.isEmpty else {
                notice = "That playlist has no videos, or it is private."
                return
            }
            enqueue(entries, origin: .playlist)
        } catch {
            notice = "Couldn't read the playlist. \(error.localizedDescription)"
        }
    }

    private func enqueue(_ entries: [PlaylistEntry], origin: RunKind) {
        var waiting = Set(items.filter { $0.status == .queued || $0.status == .running }.map { Self.videoKey($0.url) })
        var skipped = 0
        var added = 0
        for entry in entries {
            let key = Self.videoKey(entry.url)
            guard !waiting.contains(key) else {
                skipped += 1
                continue
            }
            waiting.insert(key)
            items.append(QueueItem(url: entry.url, title: entry.title.isEmpty ? nil : entry.title, origin: origin))
            added += 1
        }
        switch (added, skipped) {
        case (_, 0): notice = nil
        case (0, _): notice = "Already in the queue."
        default: notice = "\(skipped) already in the queue, skipped."
        }
        save()
        start()
    }

    // MARK: Running

    /// Starts or resumes working through queued items.
    func start() {
        guard items.contains(where: { $0.status == .queued }) else { return }
        // Resume pressed while the loop is still winding down after Stop.
        if loopTask != nil {
            stopRequested = false
            return
        }
        stopRequested = false
        isRunning = true
        loopTask = Task { await runLoop() }
    }

    /// Waits until the queue has nothing left to do (for tests).
    func waitUntilIdle() async {
        while let task = loopTask {
            await task.value
        }
    }

    private func runLoop() async {
        var pauseFirst = false
        while !stopRequested, items.contains(where: { $0.status == .queued }) {
            if pauseFirst, delayNanoseconds > 0 {
                try? await Task.sleep(nanoseconds: delayNanoseconds)
                pauseFirst = false
                continue  // check Stop again, and pick after the pause: the order may have changed
            }
            guard let next = items.first(where: { $0.status == .queued }) else { break }
            await run(itemID: next.id)
            pauseFirst = true
        }
        isRunning = false
        loopTask = nil
        stopRequested = false
    }

    private func run(itemID: UUID) async {
        guard let index = index(of: itemID) else { return }
        items[index].status = .running
        items[index].errorMessage = nil
        save()
        let url = items[index].url
        let settings = settings
        let runner = runner
        let task = Task { try await runner.transcribeQueued(url: url, settings: settings) }
        currentTask = task
        let result: Result<TranscriptFiles, Error>
        do {
            result = .success(try await task.value)
        } catch {
            result = .failure(error)
        }
        currentTask = nil
        let wasCancelled = cancelledItemID == itemID
        cancelledItemID = nil
        guard let index = self.index(of: itemID) else { return }
        switch result {
        case let .success(files):
            // The files exist even if Cancel came too late to stop the run,
            // so they belong in the Library either way.
            let record = TranscriptRecord.make(files: files, sourceURL: url, kind: items[index].origin)
            library?.add(record)
            items[index].status = .done
            items[index].files = [files.original] + files.extras
            items[index].recordID = record.id
            if items[index].title == nil { items[index].title = record.title }
        case let .failure(error):
            if wasCancelled || Self.isCancellation(error) {
                items[index].status = .cancelled
            } else {
                items[index].status = .failed
                items[index].errorMessage = error.localizedDescription
            }
        }
        save()
    }

    private static func isCancellation(_ error: Error) -> Bool {
        if error is CancellationError { return true }
        if case TranscriptionRunnerError.cancelled = error { return true }
        return false
    }

    // MARK: Controls

    /// Stops the running video and pauses the queue. Queued items stay.
    func stop() {
        stopRequested = true
        if let current { cancel(current) }
    }

    /// Cancels one item: the running one stops, a queued one is skipped.
    func cancel(_ item: QueueItem) {
        guard let index = index(of: item.id) else { return }
        switch items[index].status {
        case .running:
            cancelledItemID = item.id
            currentTask?.cancel()
        case .queued:
            items[index].status = .cancelled
            save()
        default:
            break
        }
    }

    /// Puts a failed or cancelled item back in line.
    func retry(_ item: QueueItem) {
        guard let index = index(of: item.id), items[index].canRetry else { return }
        items[index].status = .queued
        items[index].errorMessage = nil
        save()
        start()
    }

    func retryFailed() {
        for index in items.indices where items[index].status == .failed {
            items[index].status = .queued
            items[index].errorMessage = nil
        }
        save()
        start()
    }

    /// Removes an item that is not running. Its files, if any, stay on disk.
    func remove(_ item: QueueItem) {
        guard let index = index(of: item.id), items[index].status != .running else { return }
        items.remove(at: index)
        save()
    }

    /// Removes the videos that finished, and the ones that were cancelled.
    func clearFinished() {
        items.removeAll { $0.status == .done || $0.status == .cancelled }
        notice = nil
        save()
    }

    func move(_ item: QueueItem, by offset: Int) {
        guard let from = index(of: item.id) else { return }
        let to = min(max(from + offset, 0), items.count - 1)
        guard to != from else { return }
        items.insert(items.remove(at: from), at: to)
        save()
    }

    func moveToTop(_ item: QueueItem) {
        guard let from = index(of: item.id), from > 0 else { return }
        items.insert(items.remove(at: from), at: 0)
        save()
    }

    // MARK: Helpers

    private func index(of id: UUID) -> Int? {
        items.firstIndex { $0.id == id }
    }

    /// The bare playlist IDs `ytt` accepts. Keep in step with
    /// `_PLAYLIST_ID_RE` in `src/ytt/youtube.py`.
    private static let playlistIDPattern =
        "^(?:(?:PL|LL|EC|UU|FL|RD|UL|TL|PU|OLAK5uy_)[A-Za-z0-9_-]{10,}|RDMM|WL|LL|LM)$"

    /// Same rule as `ytt`: a bare playlist ID, or a `list=` link without
    /// `watch?v=`, is a playlist.
    static func isPlaylistURL(_ url: String) -> Bool {
        let trimmed = url.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.range(of: playlistIDPattern, options: .regularExpression) != nil { return true }
        return url.contains("list=") && !url.contains("watch?v=")
    }

    /// The video ID when the link has one, so `youtu.be/x` and
    /// `youtube.com/watch?v=x` count as the same video.
    static func videoKey(_ url: String) -> String {
        let trimmed = url.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let components = URLComponents(string: trimmed) else { return trimmed }
        if let id = components.queryItems?.first(where: { $0.name == "v" })?.value, !id.isEmpty {
            return id
        }
        let host = components.host?.lowercased() ?? ""
        let parts = components.path.split(separator: "/").map(String.init)
        if host.hasSuffix("youtu.be"), let id = parts.first { return id }
        if host.contains("youtube.com"), parts.count >= 2, ["shorts", "live", "embed"].contains(parts[0]) {
            return parts[1]
        }
        return trimmed
    }

    // MARK: Persistence

    private struct Saved: Codable {
        var items: [QueueItem]
    }

    private func load() {
        guard let fileURL, let data = try? Data(contentsOf: fileURL),
              let saved = try? JSONDecoder().decode(Saved.self, from: data) else { return }
        // A run cut short by quitting starts over; it never finished.
        items = saved.items.map { item in
            var item = item
            if item.status == .running { item.status = .queued }
            return item
        }
    }

    private func save() {
        guard let fileURL else { return }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let data = try? encoder.encode(Saved(items: items)) {
            try? data.write(to: fileURL, options: .atomic)
        }
    }
}
