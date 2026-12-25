import Foundation
import XCTest
@testable import YTTranscribeApp

/// Runner whose result depends on the URL, for queue tests.
@MainActor
private final class QueueStubRunner: TranscriptionRunning {
    var failing: Set<String> = []
    var playlists: [String: [PlaylistEntry]] = [:]
    /// URLs that wait until cancelled.
    var hanging: Set<String> = []
    private(set) var ran: [String] = []

    nonisolated func transcribe(url: String, settings: AppSettings) async throws -> TranscriptFiles {
        try await transcribeQueued(url: url, settings: settings)
    }

    nonisolated func review(url: String, settings: AppSettings) async throws -> TranscriptFiles {
        throw TranscriptionRunnerError.missingOutput
    }

    nonisolated func transcribeQueued(url: String, settings: AppSettings) async throws -> TranscriptFiles {
        try await handle(url)
    }

    private func handle(_ url: String) async throws -> TranscriptFiles {
        ran.append(url)
        if hanging.contains(url) {
            while !Task.isCancelled { try? await Task.sleep(nanoseconds: 5_000_000) }
            throw TranscriptionRunnerError.cancelled
        }
        if failing.contains(url) {
            throw TranscriptionRunnerError.commandFailed(status: 1, detail: "ytt: working\nerror: video unavailable")
        }
        let id = TranscriptionQueue.videoKey(url)
        return TranscriptFiles(original: URL(fileURLWithPath: "/tmp/Video \(id) [\(id)].txt"))
    }

    nonisolated func playlistEntries(url: String, settings: AppSettings) async throws -> [PlaylistEntry] {
        try await entries(url)
    }

    private func entries(_ url: String) throws -> [PlaylistEntry] {
        guard let entries = playlists[url] else {
            throw TranscriptionRunnerError.commandFailed(status: 1, detail: "private playlist")
        }
        return entries
    }
}

@MainActor
final class TranscriptionQueueTests: XCTestCase {
    private let a = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
    private let b = "https://www.youtube.com/watch?v=bbbbbbbbbbb"
    private let c = "https://www.youtube.com/watch?v=ccccccccccc"

    private func makeQueue(_ runner: QueueStubRunner, library: LibraryStore? = nil, fileURL: URL? = nil)
        -> TranscriptionQueue
    {
        TranscriptionQueue(settings: .defaults, runner: runner, library: library, fileURL: fileURL, delayNanoseconds: 0)
    }

    func testRunsItemsInOrderAndAddsEachToTheLibrary() async {
        let runner = QueueStubRunner()
        let library = LibraryStore(fileURL: nil)
        let queue = makeQueue(runner, library: library)
        await queue.add(urls: [a, b], origin: .batch)
        await queue.waitUntilIdle()
        XCTAssertEqual(runner.ran, [a, b])
        XCTAssertEqual(queue.items.map(\.status), [.done, .done])
        XCTAssertEqual(library.records.count, 2)
        XCTAssertEqual(Set(library.records.map(\.sourceURL)), [a, b])
        XCTAssertEqual(queue.items[0].recordID, library.records.first { $0.sourceURL == a }?.id)
        XCTAssertEqual(queue.fractionComplete, 1)
        XCTAssertFalse(queue.isRunning)
    }

    func testOneFailureDoesNotStopTheQueueAndKeepsTheReason() async {
        let runner = QueueStubRunner()
        runner.failing = [a]
        let library = LibraryStore(fileURL: nil)
        let queue = makeQueue(runner, library: library)
        await queue.add(urls: [a, b], origin: .batch)
        await queue.waitUntilIdle()
        XCTAssertEqual(queue.items.map(\.status), [.failed, .done])
        XCTAssertEqual(queue.items[0].errorSummary, "error: video unavailable")
        XCTAssertEqual(library.records.map(\.sourceURL), [b])
    }

    func testRetryRunsOnlyTheFailedItem() async {
        let runner = QueueStubRunner()
        runner.failing = [a]
        let queue = makeQueue(runner)
        await queue.add(urls: [a, b], origin: .batch)
        await queue.waitUntilIdle()
        runner.failing = []
        queue.retryFailed()
        await queue.waitUntilIdle()
        XCTAssertEqual(runner.ran, [a, b, a])
        XCTAssertEqual(queue.items.map(\.status), [.done, .done])
        XCTAssertNil(queue.items[0].errorMessage)
    }

    func testDuplicatesOfWaitingVideosAreSkipped() async {
        let runner = QueueStubRunner()
        runner.hanging = [a]
        let queue = makeQueue(runner)
        await queue.add(urls: [a, b, "https://youtu.be/bbbbbbbbbbb"], origin: .batch)
        XCTAssertEqual(queue.items.map(\.url), [a, b])
        XCTAssertNotNil(queue.notice)
        queue.stop()
        await queue.waitUntilIdle()
    }

    func testPlaylistBecomesOneItemPerVideoWithTitles() async {
        let runner = QueueStubRunner()
        let list = "https://www.youtube.com/playlist?list=PL1"
        runner.playlists[list] = [PlaylistEntry(url: a, title: "First"), PlaylistEntry(url: b, title: "")]
        let queue = makeQueue(runner)
        await queue.add(urls: [list, c], origin: .batch)
        await queue.waitUntilIdle()
        XCTAssertEqual(queue.items.map(\.url), [a, b, c])
        XCTAssertEqual(queue.items.map(\.origin), [.playlist, .playlist, .batch])
        XCTAssertEqual(queue.items[0].title, "First")
        // Filled in from the transcript's file name once done.
        XCTAssertEqual(queue.items[1].title, "Video bbbbbbbbbbb")
    }

    func testUnreadablePlaylistShowsANoticeAndAddsNothing() async {
        let queue = makeQueue(QueueStubRunner())
        await queue.addPlaylist(url: "https://www.youtube.com/playlist?list=gone")
        XCTAssertTrue(queue.items.isEmpty)
        XCTAssertTrue(queue.expanding.isEmpty)
        XCTAssertEqual(queue.notice?.contains("private playlist"), true)
    }

    func testCancelRunningItemMarksItCancelledAndMovesOn() async throws {
        let runner = QueueStubRunner()
        runner.hanging = [a]
        let queue = makeQueue(runner)
        await queue.add(urls: [a, b], origin: .batch)
        try await waitFor { queue.current?.url == self.a }
        queue.cancel(queue.items[0])
        await queue.waitUntilIdle()
        XCTAssertEqual(queue.items.map(\.status), [.cancelled, .done])
    }

    func testStopPausesAndLeavesWaitingItemsQueued() async throws {
        let runner = QueueStubRunner()
        runner.hanging = [a]
        let queue = makeQueue(runner)
        await queue.add(urls: [a, b], origin: .batch)
        try await waitFor { queue.current != nil }
        queue.stop()
        await queue.waitUntilIdle()
        XCTAssertEqual(queue.items.map(\.status), [.cancelled, .queued])
        XCTAssertFalse(queue.isRunning)
        queue.start()
        await queue.waitUntilIdle()
        XCTAssertEqual(queue.items.map(\.status), [.cancelled, .done])
    }

    func testReorderAndRemove() async throws {
        let runner = QueueStubRunner()
        runner.hanging = [a]
        let queue = makeQueue(runner)
        await queue.add(urls: [a, b, c], origin: .batch)
        try await waitFor { queue.current?.url == self.a }
        func item(_ url: String) -> QueueItem { queue.items.first { $0.url == url }! }
        queue.moveToTop(item(c))
        XCTAssertEqual(queue.items.map(\.url), [c, a, b])
        queue.move(item(c), by: 1)
        XCTAssertEqual(queue.items.map(\.url), [a, c, b])
        // The running item cannot be removed; a waiting one can.
        queue.remove(item(a))
        queue.remove(item(b))
        XCTAssertEqual(queue.items.map(\.url), [a, c])
        queue.stop()
        await queue.waitUntilIdle()
    }

    func testClearFinishedKeepsFailedItems() async {
        let runner = QueueStubRunner()
        runner.failing = [b]
        let queue = makeQueue(runner)
        await queue.add(urls: [a, b], origin: .batch)
        await queue.waitUntilIdle()
        queue.clearFinished()
        XCTAssertEqual(queue.items.map(\.url), [b])
    }

    func testUnfinishedItemsSurviveARelaunchAndWaitForResume() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let file = dir.appendingPathComponent("queue.json")
        let runner = QueueStubRunner()
        runner.hanging = [a]
        let first = makeQueue(runner, fileURL: file)
        await first.add(urls: [a, b], origin: .batch)
        try await waitFor { first.current != nil }
        // Simulate quitting mid-run: a fresh queue reads the saved file.
        let second = makeQueue(QueueStubRunner(), fileURL: file)
        XCTAssertEqual(second.items.map(\.status), [.queued, .queued])
        XCTAssertFalse(second.isRunning)
        first.stop()
        await first.waitUntilIdle()
    }

    func testVideoKeyMatchesCommonLinkShapes() {
        XCTAssertEqual(TranscriptionQueue.videoKey("https://www.youtube.com/watch?v=abc123DEF45&t=10"), "abc123DEF45")
        XCTAssertEqual(TranscriptionQueue.videoKey("https://youtu.be/abc123DEF45?si=x"), "abc123DEF45")
        XCTAssertEqual(TranscriptionQueue.videoKey("https://www.youtube.com/shorts/abc123DEF45"), "abc123DEF45")
        XCTAssertTrue(TranscriptionQueue.isPlaylistURL("https://www.youtube.com/playlist?list=PL1"))
        XCTAssertFalse(TranscriptionQueue.isPlaylistURL("https://www.youtube.com/watch?v=abc&list=PL1"))
    }

    /// Same bare IDs as `_PLAYLIST_ID_RE` in `src/ytt/youtube.py`.
    func testBarePlaylistIDsArePlaylists() {
        for prefix in ["PL", "LL", "EC", "UU", "FL", "RD", "UL", "TL", "PU", "OLAK5uy_"] {
            XCTAssertTrue(TranscriptionQueue.isPlaylistURL(prefix + "abcDEF12_-"), prefix)
            XCTAssertFalse(TranscriptionQueue.isPlaylistURL(prefix + "abcDEF12_"), prefix)
        }
        for id in ["RDMM", "WL", "LL", "LM", " PLabcDEF12_-\n"] {
            XCTAssertTrue(TranscriptionQueue.isPlaylistURL(id), id)
        }
        for other in ["", "PL", "abc123DEF45", "PLabcDEF123", "plabcDEF12_-", "PLabcDEF12_-!", "xPLabcDEF12_-"] {
            XCTAssertFalse(TranscriptionQueue.isPlaylistURL(other), other)
        }
    }

    private func waitFor(_ condition: @escaping @MainActor () -> Bool, timeout: TimeInterval = 2) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition() {
            if Date() > deadline {
                XCTFail("condition not met in time")
                throw CancellationError()
            }
            try await Task.sleep(nanoseconds: 5_000_000)
        }
    }
}
