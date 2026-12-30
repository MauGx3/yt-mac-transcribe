// [AI-GENERATED] Claude Code agent; pending human review.
import AppKit
import SwiftUI

/// The queue card on the Transcribe screen: overall progress, controls,
/// and one row per video.
struct QueueCard: View {
    let queue: TranscriptionQueue
    /// True while a single video runs; the queue must not start alongside it.
    var isBusy = false
    var showLibrary: () -> Void = {}

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            header
            if !queue.expanding.isEmpty {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Reading the playlist…").foregroundStyle(.secondary)
                }
            }
            if let notice = queue.notice {
                Label(notice, systemImage: "info.circle")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
            }
            if !queue.items.isEmpty {
                Divider()
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(queue.items) { item in
                        QueueRow(queue: queue, item: item, isBusy: isBusy)
                        if item.id != queue.items.last?.id {
                            Divider().padding(.leading, 30)
                        }
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(18)
        .background(Color(nsColor: .controlBackgroundColor), in: .rect(cornerRadius: 14))
        .overlay(RoundedRectangle(cornerRadius: 14).strokeBorder(Color(nsColor: .separatorColor)))
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline) {
                Text("Queue").font(.headline)
                Text(summary)
                    .font(.callout)
                    .foregroundStyle(.secondary)
                Spacer()
                controls
            }
            if queue.total > 0 {
                ProgressView(value: queue.fractionComplete)
                    .accessibilityLabel("Queue progress")
                    .accessibilityValue(summary)
            }
        }
    }

    private var summary: String {
        var parts = ["\(queue.doneCount) of \(queue.total) done"]
        if queue.failedCount > 0 { parts.append("\(queue.failedCount) failed") }
        if !queue.isRunning, queue.waitingCount > 0 { parts.append("paused") }
        return parts.joined(separator: " · ")
    }

    @ViewBuilder
    private var controls: some View {
        HStack(spacing: 8) {
            if queue.isRunning {
                Button("Stop") { queue.stop() }
                    .help("Stop the current video and pause the queue. Waiting videos stay in line.")
                    .keyboardShortcut(.cancelAction)
            } else if queue.waitingCount > 0 {
                Button("Resume") { queue.start() }
                    .disabled(isBusy)
            }
            if queue.failedCount > 0 {
                Button("Retry Failed") { queue.retryFailed() }
                    .disabled(isBusy)
            }
            if queue.doneCount > 0 {
                Button("Open Library", action: showLibrary)
            }
            if queue.items.contains(where: { $0.status == .done || $0.status == .cancelled }) {
                Button("Clear Finished") { queue.clearFinished() }
                    .help("Remove finished and cancelled videos from the queue. Transcripts stay in the Library.")
            }
        }
        .appSecondaryButtonStyle()
        .controlSize(.small)
    }
}

/// One video in the queue.
private struct QueueRow: View {
    let queue: TranscriptionQueue
    let item: QueueItem
    let isBusy: Bool

    var body: some View {
        HStack(alignment: .center, spacing: 10) {
            statusIcon
                .frame(width: 20)
            VStack(alignment: .leading, spacing: 2) {
                Text(item.displayTitle)
                    .lineLimit(1)
                    .truncationMode(.tail)
                Text(detail)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                    .textSelection(.enabled)
            }
            .help(item.errorMessage ?? item.url)
            Spacer(minLength: 8)
            actions
        }
        .padding(.vertical, 8)
        .accessibilityElement(children: .contain)
        .contextMenu { menu }
    }

    @ViewBuilder
    private var statusIcon: some View {
        switch item.status {
        case .running:
            ProgressView().controlSize(.small).accessibilityLabel("Transcribing")
        case .queued:
            Image(systemName: "clock").foregroundStyle(.secondary).accessibilityLabel("Waiting")
        case .done:
            Image(systemName: "checkmark.circle.fill").foregroundStyle(.green).accessibilityLabel("Done")
        case .failed:
            Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange).accessibilityLabel("Failed")
        case .cancelled:
            Image(systemName: "minus.circle").foregroundStyle(.secondary).accessibilityLabel("Cancelled")
        }
    }

    /// Status in words, so it never depends on the icon's color.
    private var detail: String {
        switch item.status {
        case .queued: return "Waiting"
        case .running: return "Transcribing… captions first, or the audio on this Mac when there are none."
        case .done: return "Saved to the Library"
        case .failed: return "Failed: " + (item.errorSummary ?? "ytt stopped with an error.")
        case .cancelled: return "Cancelled"
        }
    }

    @ViewBuilder
    private var actions: some View {
        HStack(spacing: 4) {
            switch item.status {
            case .running:
                iconButton("Cancel", systemImage: "xmark.circle") { queue.cancel(item) }
            case .queued:
                iconButton("Remove", systemImage: "trash") { queue.remove(item) }
            case .failed, .cancelled:
                iconButton("Retry", systemImage: "arrow.clockwise") { queue.retry(item) }
                    .disabled(isBusy)
                iconButton("Remove", systemImage: "trash") { queue.remove(item) }
            case .done:
                if let file = item.files.first {
                    iconButton("Open", systemImage: "doc.text") { NSWorkspace.shared.open(file) }
                    iconButton("Show in Finder", systemImage: "folder") {
                        NSWorkspace.shared.activateFileViewerSelecting(item.files)
                    }
                }
            }
        }
        .buttonStyle(.borderless)
    }

    private func iconButton(_ title: String, systemImage: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Label(title, systemImage: systemImage).labelStyle(.iconOnly)
        }
        .help(title)
        .accessibilityLabel("\(title) \(item.displayTitle)")
    }

    @ViewBuilder
    private var menu: some View {
        if item.status == .queued || item.canRetry {
            Button("Move to Top") { queue.moveToTop(item) }
            Button("Move Up") { queue.move(item, by: -1) }
            Button("Move Down") { queue.move(item, by: 1) }
            Divider()
        }
        if item.canRetry {
            Button("Retry") { queue.retry(item) }
                .disabled(isBusy)
        }
        if item.status == .running || item.status == .queued {
            Button("Cancel") { queue.cancel(item) }
        }
        if let message = item.errorMessage {
            Button("Copy Error Details") {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(message, forType: .string)
            }
        }
        Button("Copy Link") {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(item.url, forType: .string)
        }
        if item.status != .running {
            Divider()
            Button("Remove from Queue", role: .destructive) { queue.remove(item) }
        }
    }
}

#Preview {
    QueueCard(queue: TranscriptionQueue(settings: .defaults, runner: TranscriptionRunner(), library: nil))
        .padding()
        .frame(width: 680)
}
