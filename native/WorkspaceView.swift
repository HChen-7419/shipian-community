import AppKit
import SwiftUI
import UniformTypeIdentifiers

struct WorkspaceView: View {
    @EnvironmentObject private var model: AppModel
    @State private var selection = Set<String>()
    @State private var dropTargeted = false
    @State private var showingRemove = false
    @State private var detailedTask: MediaTask?

    var body: some View {
        NavigationSplitView {
            sidebar.navigationSplitViewColumnWidth(min: 180, ideal: 220, max: 280)
        } detail: {
            VStack(spacing: 0) { linkBar; scopeBar; taskTable; overallBar }
                .navigationTitle(model.groupTitle)
                .navigationSubtitle(model.selectedBatch?.folder.replacingOccurrences(of: NSHomeDirectory(), with: "~") ?? "拾片 · 社区版")
                .toolbar {
                    ToolbarItemGroup {
                        Button { model.chooseFiles() } label: { Label("导入文件", systemImage: "doc.badge.plus") }
                            .help("自动建立同名文件夹并下载")
                        Button { model.chooseDirectory() } label: { Label("保存位置", systemImage: "folder.badge.gearshape") }
                            .help("选择后续新任务的保存目录")
                    }
                }
                .searchable(text: $model.search, placement: .toolbar, prompt: "搜索任务")
        }
        .onChange(of: model.selectedGroup) { _, _ in selection.removeAll() }
        .onDrop(of: [UTType.fileURL.identifier], isTargeted: $dropTargeted, perform: model.acceptDrop)
        .overlay {
            if dropTargeted {
                ZStack {
                    Color.accentColor.opacity(0.10)
                    VStack(spacing: 12) {
                        Image(systemName: "tray.and.arrow.down.fill").font(.system(size: 40))
                        Text("松开以导入文本文件").font(.title2.weight(.medium))
                        Text("自动建立同名文件夹并开始下载").foregroundStyle(.secondary)
                    }.padding(32).background(.regularMaterial, in: RoundedRectangle(cornerRadius: 8))
                }.allowsHitTesting(false)
            }
        }
        .alert("无法完成操作", isPresented: Binding(
            get: { model.alertMessage != nil }, set: { if !$0 { model.alertMessage = nil } }
        )) { Button("知道了", role: .cancel) { model.alertMessage = nil } }
        message: { Text(model.alertMessage ?? "") }
        .confirmationDialog("移除选中的记录？视频与临时文件会保留。", isPresented: $showingRemove) {
            Button("移除记录", role: .destructive) {
                let ids = Array(selection); selection.removeAll()
                Task { await model.action(ids, "remove") }
            }
        }
        .confirmationDialog("删除文件批次？", isPresented: Binding(
            get: { model.pendingBatchRemoval != nil },
            set: { if !$0 { model.pendingBatchRemoval = nil } }
        ), titleVisibility: .visible) {
            if let removal = model.pendingBatchRemoval,
               let batch = model.snapshot?.batches.first(where: { $0.id == removal.id }) {
                Button("停止未完成任务并删除批次", role: .destructive) {
                    model.pendingBatchRemoval = nil
                    Task { await model.removeBatch(batch, confirmed: true) }
                }
            }
            Button("取消", role: .cancel) { model.pendingBatchRemoval = nil }
        } message: {
            if let removal = model.pendingBatchRemoval {
                Text("“\(removal.name)”中还有 \(removal.unfinished) 项未完成任务。继续将停止这些任务并移除该批次的所有任务记录。已下载视频、临时文件和原文件夹不会删除。")
            }
        }
        .sheet(item: $detailedTask) { task in FormatSheet(task: task).environmentObject(model) }
    }

    private var sidebar: some View {
        List(selection: $model.selectedGroup) {
            Section("资料库") {
                Label("全部任务", systemImage: "tray.full").tag("all")
                Label("正在下载", systemImage: "arrow.down.circle").tag("active")
                Label("已完成", systemImage: "checkmark.circle").tag("completed")
                Label("失败任务", systemImage: "exclamationmark.circle").tag("error")
            }
            if let batches = model.snapshot?.batches, !batches.isEmpty {
                Section("文件批次") {
                    ForEach(batches) { batch in
                        HStack {
                            Image(systemName: "folder")
                            Text(batch.name).lineLimit(1)
                            Spacer(minLength: 4)
                            Text("\(batch.summary.completed)/\(batch.summary.count)")
                                .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                        }.tag("batch:" + batch.id).help(batch.folder)
                            .contextMenu {
                                Button { Task { await model.reveal(batch: batch) } } label: {
                                    Label("打开文件夹", systemImage: "folder")
                                }
                                Divider()
                                Button(role: .destructive) { Task { await model.removeBatch(batch) } } label: {
                                    Label("删除批次…", systemImage: "trash")
                                }
                            }
                    }
                }
            }
        }
        .listStyle(.sidebar)
        .safeAreaInset(edge: .bottom) {
            HStack(spacing: 6) {
                Circle().fill(model.connected ? Color.green : Color.orange).frame(width: 6, height: 6)
                Text(model.snapshot?.engine.version.map { "yt-dlp \($0)" } ?? "连接引擎中…")
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
            }.padding(12)
        }
    }

    private var linkBar: some View {
        HStack(spacing: 10) {
            Image(systemName: "link").foregroundStyle(.secondary)
            TextField("粘贴视频链接或分享文本", text: $model.linkText)
                .textFieldStyle(.roundedBorder)
                .onSubmit { Task { await model.addLinks() } }
                .onChange(of: model.linkText) { old, value in model.linkChanged(from: old, to: value) }
            Button("解析链接") { Task { await model.addLinks() } }
                .buttonStyle(.borderedProminent).disabled(!model.connected || model.linkText.isEmpty)
        }.padding(.horizontal, 18).padding(.vertical, 14)
    }

    private var scopeBar: some View {
        HStack(spacing: 14) {
            Text("\(model.tasks.count) 项任务").foregroundStyle(.secondary)
            Picker("标签", selection: $model.source) {
                Text("所有标签").tag("")
                ForEach(model.sources, id: \.self) { id in Text(model.sourceName(id)).tag(id) }
            }.labelsHidden().frame(width: 150)
            Spacer()
            if !selection.isEmpty {
                Text("已选 \(selection.count) 项").foregroundStyle(.secondary)
                Button { showingRemove = true } label: { Image(systemName: "trash") }.help("移除所选记录")
            }
            Button {
                let tasks = selection.isEmpty ? model.tasks : model.tasks.filter { selection.contains($0.id) }
                Task { await model.action(tasks.filter(\.canStart).map(\.id), "start") }
            } label: { Label(selection.isEmpty ? "开始全部" : "开始所选", systemImage: "play.fill") }
                .disabled(!model.tasks.contains(where: \.canStart))
            Button {
                Task { await model.action(model.tasks.filter { $0.isActive || $0.status == "parsing" }.map(\.id), "pause") }
            } label: { Image(systemName: "pause.fill") }
                .help("暂停当前列表的下载与自动开始").disabled(!model.tasks.contains { $0.isActive || $0.status == "parsing" })
            if let batch = model.selectedBatch {
                Button { Task { await model.reveal(batch: batch) } } label: { Image(systemName: "folder") }
                    .help("打开批次文件夹")
            }
        }.font(.system(size: 12)).controlSize(.small)
            .padding(.horizontal, 18).padding(.bottom, 12)
    }

    private var taskTable: some View {
        NativeTaskTable(tasks: model.tasks, selection: $selection,
                        sources: Dictionary(uniqueKeysWithValues: (model.snapshot?.platforms ?? []).map { ($0.id, $0.name) })) { task, command in
            switch command {
            case "source": model.source = task.platform
            case "reveal": Task { await model.reveal(task: task) }
            case "options": Task { detailedTask = await model.loadFormats(task) }
            default: Task { await model.action([task.id], command) }
            }
        }
        .overlay {
            if model.tasks.isEmpty {
                VStack(spacing: 10) {
                    Image(systemName: "tray.and.arrow.down").font(.system(size: 34)).foregroundStyle(.secondary)
                    Text(model.snapshot?.tasks.isEmpty == false ? "没有符合条件的任务" : "拖入文本文件，建立下载批次")
                        .font(.headline)
                    if model.snapshot?.tasks.isEmpty != false { Button("选择文本文件…") { model.chooseFiles() } }
                }.padding(24)
            }
        }
    }

    private var overallBar: some View {
        VStack(spacing: 0) {
            Divider()
            HStack(spacing: 24) {
                VStack(alignment: .leading, spacing: 7) {
                    HStack {
                        Text("总进度").fontWeight(.medium)
                        if let summary = model.snapshot?.summary {
                            Text("\(summary.completed) / \(summary.count) 项完成 · \(summary.progress, specifier: "%.1f")%")
                                .monospacedDigit()
                            if summary.progress_basis == "tasks" && summary.count > 0 {
                                Text("按任务估算").foregroundStyle(.secondary).font(.caption)
                            }
                            if summary.failed > 0 { Text("\(summary.failed) 项失败").foregroundStyle(.red) }
                        }
                    }.font(.system(size: 12))
                    ProgressView(value: (model.snapshot?.summary.progress ?? 0) / 100).frame(maxWidth: 430)
                    if let summary = model.snapshot?.summary {
                        HStack(spacing: 14) {
                            Text(totalSizeText(summary))
                            Text(summary.count == 0 ? "暂无任务" :
                                    summary.completed == summary.count ? "全部完成" :
                                    summary.active == 0 ? "等待开始或继续" :
                                    "预计剩余 " + durationText(summary.eta_seconds))
                        }.font(.system(size: 12).monospacedDigit()).foregroundStyle(.secondary)
                    }
                    Text(model.notice).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                }
                Spacer(minLength: 20)
                VStack(alignment: .trailing, spacing: 4) {
                    Text(speedText(model.snapshot?.summary.speed)).font(.system(size: 20, weight: .medium).monospacedDigit())
                    Text("总下载速度 · \(model.snapshot?.summary.transferring ?? model.snapshot?.summary.active ?? 0) 项下载 · \(model.snapshot?.summary.queued ?? 0) 项排队")
                        .font(.caption).foregroundStyle(.secondary).lineLimit(1)
                }
            }.padding(.horizontal, 20).padding(.vertical, 13)
        }
    }
    private func totalSizeText(_ summary: TransferSummary) -> String {
        if let total = summary.total_bytes ?? summary.estimated_total_bytes {
            return "总大小 \(summary.size_estimated == true ? "约 " : "")\(byteText(total)) · 已下载 \(byteText(summary.downloaded))"
        }
        let unknown = summary.unknown_total_count ?? summary.unknown_size
        return "已知总量 \(byteText(summary.known_total_bytes ?? summary.downloaded)) · \(unknown) 项大小待定"
    }
}

struct FormatSheet: View {
    let task: MediaTask
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var format = "auto"
    @State private var quality = "best"
    @State private var container = "original"
    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            Text("下载选项").font(.title2.weight(.semibold))
            Text(task.title).lineLimit(2).foregroundStyle(.secondary)
            Form {
                Picker("视频格式", selection: $format) {
                    Text("自动选择").tag("auto")
                    ForEach(task.formats) { item in
                        Text("\(item.height.map { "\(Int($0))p" } ?? "源画质") · \(item.ext.uppercased()) · \(item.id)").tag(item.id)
                    }
                }
                Picker("画质上限", selection: $quality) {
                    Text("最佳可用画质").tag("best")
                    Text("1080p").tag("1080"); Text("720p").tag("720"); Text("480p").tag("480")
                }.disabled(format != "auto")
                Picker("保存格式", selection: $container) {
                    Text("保留源格式").tag("original"); Text("封装为 MP4").tag("mp4")
                    Text("封装为 MKV").tag("mkv"); Text("仅音频 MP3").tag("audio")
                }
            }
            HStack {
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("开始下载") {
                    Task { await model.action([task.id], "start", options: ["selected_format": format, "quality": quality, "container": container]) }
                    dismiss()
                }.buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
            }
        }.padding(24).frame(width: 470)
        .onAppear { format = task.selected_format; quality = task.quality; container = task.container }
    }
}

struct PreferencesView: View {
    @EnvironmentObject private var model: AppModel
    @State private var concurrency = 3
    @State private var quality = "best"
    @State private var container = "original"
    @State private var rateLimit = 0
    var body: some View {
        Form {
            Section("下载") {
                HStack {
                    Text("保存位置"); Spacer()
                    Text(model.snapshot?.settings.download_dir.replacingOccurrences(of: NSHomeDirectory(), with: "~") ?? "-")
                        .foregroundStyle(.secondary).lineLimit(1)
                    Button("选择…") { model.chooseDirectory() }
                }
                Stepper("同时下载 \(concurrency) 项", value: $concurrency, in: 1...5)
                Picker("每项速度上限", selection: $rateLimit) {
                    Text("不限速").tag(0)
                    Text("128 KiB/s").tag(128); Text("512 KiB/s").tag(512)
                    Text("1 MiB/s").tag(1024); Text("5 MiB/s").tag(5120)
                }
                Picker("默认画质", selection: $quality) {
                    Text("最佳可用画质").tag("best"); Text("不高于 1080p").tag("1080")
                    Text("不高于 720p").tag("720"); Text("不高于 480p").tag("480")
                }
                Picker("保存格式", selection: $container) {
                    Text("保留源格式").tag("original"); Text("MP4").tag("mp4")
                    Text("MKV").tag("mkv"); Text("仅音频 MP3").tag("audio")
                }
            }
            HStack {
                Text("yt-dlp \(model.snapshot?.engine.version ?? "未检测") · FFmpeg \(model.snapshot?.engine.ffmpeg == true ? "已就绪" : "未检测")")
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("保存设置") {
                    Task { await model.saveSettings(["concurrency": concurrency, "default_quality": quality,
                                                    "container": container,
                                                    "rate_limit_kbps": rateLimit]) }
                }.buttonStyle(.borderedProminent)
            }
        }.formStyle(.grouped).padding(12).frame(width: 620, height: 380)
        .onAppear {
            if let settings = model.snapshot?.settings {
                concurrency = settings.concurrency; quality = settings.default_quality
                container = settings.container
                rateLimit = settings.rate_limit_kbps ?? 0
            }
        }
    }
}
