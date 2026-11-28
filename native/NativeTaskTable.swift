import AppKit
import SwiftUI

struct NativeTaskRow: Equatable {
    let id: String
    let title: String
    let status: String
    let source: String
    let batch: String
    let progress: Double
    let detail: String
    let speed: String
    let remaining: String
    let error: Bool
    let completed: Bool
    let indeterminate: Bool
    let primary: String
    let hasOptions: Bool

    init(task: MediaTask, sourceName: String) {
        id = task.id
        title = task.title
        status = task.status == "error" ? task.error : task.statusText
        source = sourceName
        batch = task.batch_name ?? "单独链接"
        progress = min(100, max(0, task.progress))
        let total = task.total ?? task.estimated_total
        detail = "\(byteText(task.downloaded)) / " + (task.size_estimated == true ? "约 " : "") + byteText(total)
        speed = task.status == "downloading" ? speedText(task.speed) : "-"
        remaining = task.status == "completed" ? "-" : task.status == "paused" ? "已暂停" :
            task.status == "error" ? "等待重试" : task.status == "processing" ? "合并中…" : durationText(task.remainingTime)
        error = task.status == "error"
        completed = task.status == "completed"
        indeterminate = task.status == "parsing" || (task.status == "downloading" && task.progress_known == false)
        primary = task.isActive ? "pause" : completed ? "reveal" : task.canStart ? "start" :
            task.status == "error" ? "retry" : ""
        hasOptions = task.hasFormats && !task.isActive && !completed
    }
}

struct NativeTaskTable: NSViewRepresentable {
    let tasks: [MediaTask]
    @Binding var selection: Set<String>
    let sources: [String: String]
    let onAction: (MediaTask, String) -> Void

    func makeCoordinator() -> TaskTableCoordinator {
        TaskTableCoordinator(onSelection: { selection = $0 }, onAction: onAction)
    }
    func makeNSView(context: Context) -> NSScrollView { context.coordinator.makeScrollView() }
    func updateNSView(_ scrollView: NSScrollView, context: Context) {
        context.coordinator.onSelection = { selection = $0 }
        context.coordinator.onAction = onAction
        context.coordinator.update(tasks: tasks, selected: selection, sources: sources)
    }
}

// Reuse AppKit cells and invalidate changed visible rows, not hundreds of SwiftUI row trees.
final class TaskTableCoordinator: NSObject, NSTableViewDataSource, NSTableViewDelegate {
    let table = NSTableView()
    private(set) var rows: [NativeTaskRow] = []
    private var taskByID: [String: MediaTask] = [:]
    private var cachedTasks: [String: MediaTask] = [:]
    private var sources: [String: String] = [:]
    private var updatingSelection = false
    private(set) var fullReloads = 0
    private(set) var refreshedRows = 0
    var onSelection: (Set<String>) -> Void
    var onAction: (MediaTask, String) -> Void

    init(onSelection: @escaping (Set<String>) -> Void, onAction: @escaping (MediaTask, String) -> Void) {
        self.onSelection = onSelection
        self.onAction = onAction
    }
    func makeScrollView() -> NSScrollView {
        let columns: [(String, String, CGFloat, CGFloat)] = [
            ("title", "视频 / 文件名", 275, 180), ("source", "标签", 82, 65),
            ("batch", "下载批次", 105, 80), ("progress", "进度", 195, 170),
            ("speed", "下载速度", 90, 85), ("eta", "预计剩余", 132, 110),
            ("actions", "操作", 76, 65)
        ]
        for (id, title, width, minimum) in columns {
            let column = NSTableColumn(identifier: NSUserInterfaceItemIdentifier(id))
            column.title = title; column.width = width; column.minWidth = minimum
            table.addTableColumn(column)
        }
        table.delegate = self; table.dataSource = self
        table.rowHeight = 54; table.usesAutomaticRowHeights = false
        table.intercellSpacing = NSSize(width: 10, height: 0)
        table.allowsMultipleSelection = true
        table.usesAlternatingRowBackgroundColors = false
        table.columnAutoresizingStyle = .uniformColumnAutoresizingStyle
        table.setAccessibilityLabel("下载任务")
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true; scroll.hasHorizontalScroller = true
        scroll.autohidesScrollers = true; scroll.documentView = table
        return scroll
    }
    func update(tasks: [MediaTask], selected: Set<String>, sources: [String: String]) {
        let oldRows = rows
        let oldByID = Dictionary(uniqueKeysWithValues: oldRows.map { ($0.id, $0) })
        let appearanceChanged = self.sources != sources
        rows = tasks.map { task in
            if !appearanceChanged, cachedTasks[task.id] == task, let cached = oldByID[task.id] { return cached }
            return NativeTaskRow(task: task, sourceName: sources[task.platform] ?? task.platform)
        }
        taskByID = Dictionary(uniqueKeysWithValues: tasks.map { ($0.id, $0) })
        cachedTasks = taskByID; self.sources = sources
        updatingSelection = true
        if oldRows.map(\.id) != rows.map(\.id) {
            table.reloadData()
            fullReloads += 1
        } else if !rows.isEmpty {
            let visible = table.rows(in: table.visibleRect)
            if visible.location != NSNotFound && visible.length > 0 {
                let end = min(rows.count, visible.location + visible.length)
                let changed = IndexSet((visible.location..<end).filter { rows[$0] != oldRows[$0] })
                if !changed.isEmpty {
                    table.reloadData(forRowIndexes: changed, columnIndexes: IndexSet(integersIn: 0..<table.numberOfColumns))
                    refreshedRows += changed.count
                }
            }
        }
        let indexes = IndexSet(rows.indices.filter { selected.contains(rows[$0].id) })
        if indexes != table.selectedRowIndexes { table.selectRowIndexes(indexes, byExtendingSelection: false) }
        updatingSelection = false
    }
    func numberOfRows(in tableView: NSTableView) -> Int { rows.count }
    func tableViewSelectionDidChange(_ notification: Notification) {
        guard !updatingSelection else { return }
        onSelection(Set(table.selectedRowIndexes.compactMap { rows.indices.contains($0) ? rows[$0].id : nil }))
    }
    @objc private func command(_ sender: TaskCommandButton) {
        guard let task = taskByID[sender.taskID] else { return }
        onAction(task, sender.command)
    }
    func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row index: Int) -> NSView? {
        guard rows.indices.contains(index), let column = tableColumn else { return nil }
        let row = rows[index]
        switch column.identifier.rawValue {
        case "title":
            let cell = tableView.makeView(withIdentifier: column.identifier, owner: self) as? TaskTitleCell ?? TaskTitleCell()
            cell.identifier = column.identifier; cell.title.stringValue = row.title
            cell.subtitle.stringValue = row.status
            cell.subtitle.textColor = row.error ? .systemRed : .secondaryLabelColor
            cell.toolTip = row.error ? row.status : row.title
            return cell
        case "progress":
            let cell = tableView.makeView(withIdentifier: column.identifier, owner: self) as? TaskProgressCell ?? TaskProgressCell()
            cell.identifier = column.identifier
            cell.label.stringValue = row.indeterminate ? row.status :
                String(format: "%.1f%%", row.progress) + "   " + row.detail
            cell.bar.isIndeterminate = row.indeterminate
            cell.bar.doubleValue = row.progress
            if row.indeterminate { cell.bar.startAnimation(nil) } else { cell.bar.stopAnimation(nil) }
            cell.toolTip = row.detail
            return cell
        case "actions":
            let cell = tableView.makeView(withIdentifier: column.identifier, owner: self) as? TaskActionsCell ?? TaskActionsCell()
            cell.identifier = column.identifier
            configure(cell.primary, row: row, command: row.primary)
            configure(cell.options, row: row, command: row.hasOptions ? "options" : "")
            return cell
        case "source":
            let button = tableView.makeView(withIdentifier: column.identifier, owner: self) as? TaskCommandButton ??
                TaskCommandButton(title: "", target: nil, action: nil)
            button.identifier = column.identifier; button.title = row.source
            button.isBordered = false; button.font = .systemFont(ofSize: 11)
            button.taskID = row.id; button.command = "source"; button.target = self; button.action = #selector(command(_:))
            button.toolTip = "按此标签分类"
            return button
        default:
            let cell = tableView.makeView(withIdentifier: column.identifier, owner: self) as? NSTableCellView ?? NSTableCellView()
            cell.identifier = column.identifier
            if cell.textField == nil {
                let label = NSTextField(labelWithString: "")
                label.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
                label.lineBreakMode = .byTruncatingTail; label.translatesAutoresizingMaskIntoConstraints = false
                cell.addSubview(label); cell.textField = label
                NSLayoutConstraint.activate([
                    label.leadingAnchor.constraint(equalTo: cell.leadingAnchor),
                    label.trailingAnchor.constraint(equalTo: cell.trailingAnchor),
                    label.centerYAnchor.constraint(equalTo: cell.centerYAnchor)
                ])
            }
            let id = column.identifier.rawValue
            cell.textField?.stringValue = id == "batch" ? row.batch : id == "speed" ? row.speed : row.remaining
            cell.textField?.alignment = id == "speed" ? .right : .left
            cell.textField?.textColor = id == "batch" ? .secondaryLabelColor : .labelColor
            cell.toolTip = cell.textField?.stringValue
            return cell
        }
    }
    private func configure(_ button: TaskCommandButton, row: NativeTaskRow, command: String) {
        let symbols = ["pause": "pause.fill", "start": "play.fill", "reveal": "folder",
                       "retry": "arrow.clockwise", "options": "slider.horizontal.3"]
        let labels = ["pause": "暂停下载", "start": "开始或继续下载", "reveal": "在 Finder 中显示",
                      "retry": "重新解析", "options": "选择画质和格式"]
        button.isHidden = command.isEmpty
        button.image = NSImage(systemSymbolName: symbols[command] ?? "circle", accessibilityDescription: labels[command])
        button.taskID = row.id; button.command = command; button.target = self; button.action = #selector(self.command(_:))
        button.toolTip = labels[command]; button.setAccessibilityLabel(labels[command] ?? "")
    }
}

private final class TaskCommandButton: NSButton {
    var taskID = ""
    var command = ""
}
private final class TaskTitleCell: NSTableCellView {
    let title = NSTextField(labelWithString: "")
    let subtitle = NSTextField(labelWithString: "")
    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        title.font = .systemFont(ofSize: 13); subtitle.font = .systemFont(ofSize: 11)
        for field in [title, subtitle] { field.lineBreakMode = .byTruncatingTail }
        let stack = NSStackView(views: [title, subtitle])
        stack.orientation = .vertical; stack.alignment = .leading; stack.spacing = 4
        embed(stack, in: self)
    }
    convenience init() { self.init(frame: .zero) }
    required init?(coder: NSCoder) { fatalError("init(coder:) is not supported") }
}
private final class TaskProgressCell: NSTableCellView {
    let label = NSTextField(labelWithString: "")
    let bar = NSProgressIndicator()
    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        label.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
        label.lineBreakMode = .byTruncatingTail
        bar.style = .bar; bar.minValue = 0; bar.maxValue = 100; bar.controlSize = .small
        let stack = NSStackView(views: [label, bar])
        stack.orientation = .vertical; stack.alignment = .leading; stack.spacing = 5
        embed(stack, in: self)
        bar.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
    }
    convenience init() { self.init(frame: .zero) }
    required init?(coder: NSCoder) { fatalError("init(coder:) is not supported") }
}
private final class TaskActionsCell: NSTableCellView {
    let primary = TaskCommandButton(title: "", target: nil, action: nil)
    let options = TaskCommandButton(title: "", target: nil, action: nil)
    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        for button in [primary, options] {
            button.isBordered = false
            button.widthAnchor.constraint(equalToConstant: 26).isActive = true
            button.heightAnchor.constraint(equalToConstant: 28).isActive = true
        }
        let stack = NSStackView(views: [primary, options]); stack.spacing = 8
        embed(stack, in: self)
    }
    convenience init() { self.init(frame: .zero) }
    required init?(coder: NSCoder) { fatalError("init(coder:) is not supported") }
}
private func embed(_ view: NSView, in parent: NSView) {
    view.translatesAutoresizingMaskIntoConstraints = false
    parent.addSubview(view)
    NSLayoutConstraint.activate([
        view.leadingAnchor.constraint(equalTo: parent.leadingAnchor, constant: 2),
        view.trailingAnchor.constraint(equalTo: parent.trailingAnchor, constant: -2),
        view.centerYAnchor.constraint(equalTo: parent.centerYAnchor)
    ])
}
