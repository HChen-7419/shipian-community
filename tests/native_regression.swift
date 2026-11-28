import AppKit
import Foundation

@main
struct NativeRegression {
    @MainActor static func main() throws {
        _ = NSApplication.shared
        var payload: [[String: Any]] = (0..<1000).map { index in
            ["id": "task-\(index)", "url": "https://example.invalid/test-\(index)",
             "platform": "sample", "title": "性能验证任务 \(index + 1)", "status": "completed",
             "progress": 100, "downloaded": 1_000_000, "total": 1_000_000,
             "error": "", "filename": "test.mp4", "formats": [],
             "has_formats": true, "quality": "best", "container": "original",
             "selected_format": "auto", "batch_name": "批量性能验证"]
        }
        func decode(_ value: [String: Any]) throws -> MediaTask {
            try JSONDecoder().decode(MediaTask.self, from: JSONSerialization.data(withJSONObject: value))
        }
        var tasks = try payload.map(decode)
        let coordinator = TaskTableCoordinator(onSelection: { _ in }, onAction: { _, _ in })
        let scroll = coordinator.makeScrollView()
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 650),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = scroll
        scroll.frame = window.contentView!.bounds
        window.layoutIfNeeded()
        let start = ProcessInfo.processInfo.systemUptime
        coordinator.update(tasks: tasks, selected: [], sources: ["sample": "示例"])
        coordinator.table.layoutSubtreeIfNeeded()
        let reloads = coordinator.fullReloads
        var timings: [Double] = []
        for step in 0..<100 {
            payload[0]["status"] = "downloading"
            payload[0]["progress"] = step
            payload[0]["downloaded"] = step * 10_000
            payload[0]["speed"] = 100_000
            tasks[0] = try decode(payload[0])
            let before = ProcessInfo.processInfo.systemUptime
            coordinator.update(tasks: tasks, selected: [], sources: ["sample": "示例"])
            coordinator.table.scrollRowToVisible((step * 19) % tasks.count)
            coordinator.table.layoutSubtreeIfNeeded()
            timings.append((ProcessInfo.processInfo.systemUptime - before) * 1000)
        }
        precondition(coordinator.table.numberOfRows == 1000)
        precondition(coordinator.fullReloads == reloads, "Progress must not reload the full table")
        let visibleRows = coordinator.table.rows(in: coordinator.table.visibleRect)
        precondition(visibleRows.length < 100, "Only viewport rows should be realized")
        coordinator.table.selectRowIndexes(IndexSet(integer: 900), byExtendingSelection: false)
        coordinator.update(tasks: tasks, selected: ["task-900"], sources: ["sample": "示例"])
        precondition(coordinator.table.selectedRow == 900, "Selection must survive polling")
        precondition(durationText(nil) == "估算中…")
        precondition(durationText(90).contains("1 分"))
        let row = NativeTaskRow(task: tasks[0], sourceName: "示例")
        precondition(row.remaining != "-", "Active transfers need an ETA cell")
        let sorted = timings.sorted()
        let report: [String: Any] = [
            "tasks": tasks.count, "update_and_scroll_cycles": timings.count,
            "full_reloads_during_progress": coordinator.fullReloads - reloads,
            "visible_rows": visibleRows.length, "selection_preserved": true,
            "median_update_scroll_ms": sorted[sorted.count / 2],
            "p95_update_scroll_ms": sorted[Int(Double(sorted.count) * 0.95) - 1],
            "elapsed_seconds": ProcessInfo.processInfo.systemUptime - start
        ]
        print(String(data: try JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]), encoding: .utf8)!)
        // This is an offscreen AppKit regression, not an on-screen FPS measurement.
        window.orderOut(nil)
    }
}
