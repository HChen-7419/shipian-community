import AppKit
import SwiftUI
import UniformTypeIdentifiers
import CoreFoundation

struct MediaFormat: Decodable, Identifiable, Equatable, Sendable {
    let id: String
    let ext: String
    let height: Double?
    let fps: Double?
    let vcodec: String?
    let acodec: String?
    let size: Double?
}

struct MediaTask: Decodable, Identifiable, Equatable, Sendable {
    let id: String
    let url: String
    let platform: String
    let title: String
    let status: String
    let progress: Double
    let downloaded: Double
    let total: Double?
    let speed: Double?
    let eta: Double?
    let error: String
    let filename: String
    let formats: [MediaFormat]
    let quality: String
    let container: String
    let selected_format: String
    let batch_id: String?
    let batch_name: String?
    let progress_known: Bool?
    let has_formats: Bool?
    let estimated_total: Double?
    let size_estimated: Bool?
    let eta_seconds: Double?
    var isActive: Bool { ["queued", "downloading", "processing"].contains(status) }
    var hasFormats: Bool { has_formats ?? !formats.isEmpty }
    var canStart: Bool { ["ready", "paused", "error", "canceled"].contains(status) && hasFormats }
    var remainingTime: Double? {
        guard status == "queued" || status == "downloading" else { return status == "completed" ? 0 : nil }
        if let seconds = eta_seconds { return seconds }
        if let speed = speed, speed > 0, let total = total { return max(0, total - downloaded) / speed }
        return eta
    }
    var statusText: String {
        ["parsing": "正在解析", "ready": "待下载", "queued": "等待下载", "downloading": "正在下载",
         "processing": "正在合并", "paused": "已暂停", "completed": "已完成", "error": "失败",
         "canceled": "已取消"][status] ?? status
    }
}

struct TransferSummary: Decodable, Sendable {
    let count: Int
    let completed: Int
    let active: Int
    let failed: Int
    let downloaded: Double
    let total_bytes: Double?
    let progress: Double
    let progress_basis: String
    let unknown_size: Int
    let speed: Double
    let estimated_total_bytes: Double?
    let known_total_bytes: Double?
    let unknown_total_count: Int?
    let size_estimated: Bool?
    let eta_seconds: Double?
    let unfinished: Int?
    let transferring: Int?
    let queued: Int?
}
struct DownloadBatch: Decodable, Identifiable, Sendable {
    let id: String
    let name: String
    let filename: String
    let folder: String
    let summary: TransferSummary
}
struct AppSettings: Decodable, Sendable {
    var download_dir: String
    var concurrency: Int
    var default_quality: String
    var container: String
    var rate_limit_kbps: Int?
}
struct PlatformInfo: Decodable, Identifiable, Sendable {
    let id: String
    let name: String
}
struct EngineInfo: Decodable, Sendable {
    let available: Bool
    let version: String?
    let ffmpeg: Bool
    let checking: Bool
}
struct AppSnapshot: Decodable, Sendable {
    let app: String
    let tasks: [MediaTask]
    let settings: AppSettings
    let engine: EngineInfo
    let platforms: [PlatformInfo]
    let batches: [DownloadBatch]
    let summary: TransferSummary
    let api_version: Int?
}
struct BatchRemoval: Identifiable {
    let id: String
    let name: String
    let unfinished: Int
}
func durationText(_ seconds: Double?) -> String {
    guard let seconds = seconds, seconds.isFinite, seconds >= 0 else { return "估算中…" }
    let value = Int(ceil(seconds))
    if value == 0 { return "即将完成" }
    if value < 60 { return "约 \(value) 秒" }
    if value < 3600 { return "约 \(value / 60) 分 \(value % 60) 秒" }
    if value < 86400 { return "约 \(value / 3600) 小时 \(value % 3600 / 60) 分" }
    return "约 \(value / 86400) 天 \(value % 86400 / 3600) 小时"
}
func byteText(_ value: Double?) -> String {
    guard let value = value, value.isFinite else { return "未知大小" }
    if value <= 0 { return "0 KB" }
    return ByteCountFormatter.string(fromByteCount: Int64(max(0, value)), countStyle: .file)
}
func speedText(_ value: Double?) -> String {
    guard let value = value, value > 0 else { return "0 KB/s" }
    return byteText(value) + "/s"
}
enum ServiceError: LocalizedError {
    case message(String)
    var errorDescription: String? { if case .message(let value) = self { return value }; return nil }
}

@MainActor
final class AppModel: ObservableObject {
    static let shared = AppModel()
    @Published var snapshot: AppSnapshot?
    @Published var selectedGroup = "all" { didSet { rebuildTasks() } }
    @Published var source = "" { didSet { rebuildTasks() } }
    @Published var search = "" { didSet { rebuildTasks() } }
    @Published private(set) var tasks: [MediaTask] = []
    @Published var pendingBatchRemoval: BatchRemoval?
    @Published var linkText = ""
    @Published var notice = "正在启动本地引擎…"
    @Published var alertMessage: String?
    @Published var connected = false
    @Published var importing = false
    private var service: Process?
    private var baseURL: URL?
    private var sessionToken: String?
    private var output = Data()
    private var polling: Task<Void, Never>?
    private var pasteTask: Task<Void, Never>?
    private var launchTask: Task<Void, Never>?
    private var starting = false
    private var stopping = false

    private func rebuildTasks() {
        guard let snapshot = snapshot else { tasks = []; return }
        let filtered = snapshot.tasks.filter { task in
            if selectedGroup.hasPrefix("batch:") {
                if task.batch_id != String(selectedGroup.dropFirst(6)) { return false }
            } else if selectedGroup == "active" {
                if !task.isActive && task.status != "parsing" { return false }
            } else if selectedGroup == "completed" {
                if task.status != "completed" { return false }
            } else if selectedGroup == "error" {
                if task.status != "error" { return false }
            }
            if !source.isEmpty && source != task.platform { return false }
            return search.isEmpty || task.title.localizedCaseInsensitiveContains(search)
                || sourceName(task.platform).localizedCaseInsensitiveContains(search)
                || (task.batch_name ?? "").localizedCaseInsensitiveContains(search)
        }
        if tasks != filtered { tasks = filtered }
    }
    var selectedBatch: DownloadBatch? { snapshot?.batches.first { "batch:" + $0.id == selectedGroup } }
    var groupTitle: String {
        selectedBatch?.name ?? ["all": "全部任务", "active": "正在下载", "completed": "已完成", "error": "失败任务"][selectedGroup] ?? "下载任务"
    }
    var sources: [String] { Array(Set(snapshot?.tasks.map(\.platform) ?? [])).sorted() }
    func sourceName(_ id: String) -> String { snapshot?.platforms.first { $0.id == id }?.name ?? id }

    func start() {
        guard !starting else { return }
        starting = true
        stopping = false
        guard let engine = Bundle.main.resourceURL?.appendingPathComponent("Engine/app.py"),
              FileManager.default.fileExists(atPath: engine.path) else {
            starting = false
            alertMessage = "应用内缺少解析服务，请重新构建本地应用。"; return
        }
        let files = FileManager.default
        let dataRoot = files.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("local.shipian.community", isDirectory: true)
        let downloads = files.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("拾片社区版", isDirectory: true)
        launchTask = Task { [weak self] in
            do {
                try await Task.detached(priority: .userInitiated) {
                    try FileManager.default.createDirectory(at: dataRoot, withIntermediateDirectories: true,
                                                            attributes: [.posixPermissions: 0o700])
                }.value
                guard !Task.isCancelled, let self = self, !self.stopping else { return }
                self.launchService(engine: engine, dataRoot: dataRoot, downloads: downloads)
            } catch {
                guard !Task.isCancelled, let self = self else { return }
                self.starting = false
                self.alertMessage = "无法准备本机应用数据：\(error.localizedDescription)"
            }
        }
    }

    private func launchService(engine: URL, dataRoot: URL, downloads: URL) {
        guard !stopping else { return }
        let token = UUID().uuidString + UUID().uuidString
        sessionToken = token
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = [engine.path, "--port", "0", "--data-dir", dataRoot.path,
                             "--download-dir", downloads.path]
        process.currentDirectoryURL = dataRoot
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
        environment["PYTHONUNBUFFERED"] = "1"
        environment["SHIPIAN_SESSION_TOKEN"] = token
        process.environment = environment
        let pipe = Pipe()
        process.standardOutput = pipe; process.standardError = pipe; service = process
        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty { handle.readabilityHandler = nil; return }
            Task { @MainActor in
                guard let self = self else { return }
                self.output.append(data)
                if self.output.count > 16384 { self.output = self.output.suffix(8192) }
                guard self.baseURL == nil, let value = String(data: self.output, encoding: .utf8),
                      let line = value.split(separator: "\n").first(where: { $0.hasPrefix("SHIPIAN_URL=") }),
                      let url = URL(string: String(line.dropFirst("SHIPIAN_URL=".count))),
                      url.host == "127.0.0.1" else { return }
                self.baseURL = url
                self.polling = Task { [weak self] in
                    while !Task.isCancelled {
                        await self?.refresh()
                        try? await Task.sleep(nanoseconds: 800_000_000)
                    }
                }
            }
        }
        process.terminationHandler = { [weak self] _ in
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: 500_000_000)
                guard let self = self, !self.stopping else { return }
                self.connected = false
                self.notice = "本地引擎已停止，请重新打开应用。"
                if self.baseURL == nil { self.alertMessage = "本地引擎启动失败，请确认 Python 3 可用后重新打开应用。" }
            }
        }
        do { try process.run() } catch { starting = false; alertMessage = error.localizedDescription }
    }

    func refresh() async {
        guard let baseURL = baseURL, let token = sessionToken else { return }
        do {
            var request = URLRequest(url: baseURL.appendingPathComponent("api/state").appending(queryItems: [
                URLQueryItem(name: "compact", value: "1")
            ]))
            request.timeoutInterval = 8
            request.setValue(token, forHTTPHeaderField: "X-Local-Token")
            let (data, response) = try await URLSession.shared.data(for: request)
            guard (response as? HTTPURLResponse)?.statusCode == 200 else {
                throw ServiceError.message("本地引擎连接失败。")
            }
            let decoded = try await Task.detached(priority: .userInitiated) {
                try JSONDecoder().decode(AppSnapshot.self, from: data)
            }.value
            guard decoded.app == "shipian-community" else {
                throw ServiceError.message("本地引擎不是拾片社区版。")
            }
            snapshot = decoded
            if selectedGroup.hasPrefix("batch:") && selectedBatch == nil { selectedGroup = "all" }
            rebuildTasks()
            if !connected { notice = "就绪 · 拖入文本文件可自动建立下载批次" }
            connected = true
        } catch { connected = false; notice = "连接本地引擎失败，正在重连…" }
    }
    func post(_ path: String, _ values: [String: Any]) async throws -> Data {
        guard let baseURL = baseURL, let token = sessionToken, connected else {
            throw ServiceError.message("本地引擎还未就绪，请稍后再试。")
        }
        var request = URLRequest(url: baseURL.appendingPathComponent(path))
        request.httpMethod = "POST"; request.timeoutInterval = 25
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(token, forHTTPHeaderField: "X-Local-Token")
        request.httpBody = try JSONSerialization.data(withJSONObject: values)
        let (data, response) = try await URLSession.shared.data(for: request)
        if let response = response as? HTTPURLResponse, response.statusCode >= 400 {
            let value = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            throw ServiceError.message(value?["error"] as? String ?? "请求失败。")
        }
        return data
    }
    func addLinks() async {
        pasteTask?.cancel()
        let text = linkText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        do {
            let data = try await post("api/tasks", ["text": text])
            let result = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            let count = result?["added"] as? Int ?? 0, duplicates = result?["duplicates"] as? Int ?? 0
            if count == 0 && duplicates == 0 { throw ServiceError.message("没有识别到可用的视频链接。") }
            linkText = ""; selectedGroup = "all"; source = ""
            notice = "已添加 \(count) 项解析任务" + (duplicates > 0 ? "，跳过 \(duplicates) 个重复链接" : "")
            await refresh()
        } catch { alertMessage = error.localizedDescription }
    }
    func linkChanged(from old: String, to new: String) {
        pasteTask?.cancel()
        guard new.count - old.count >= 8, new.contains("http") else { return }
        pasteTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 700_000_000)
            guard !Task.isCancelled else { return }
            self?.pasteTask = nil
            await self?.addLinks()
        }
    }
    func chooseFiles() {
        let panel = NSOpenPanel()
        panel.title = "导入链接文本文件"
        panel.message = "每个文件自动建立同名文件夹，并开始解析与下载。"
        panel.canChooseDirectories = false; panel.allowsMultipleSelection = true
        panel.allowedContentTypes = [.plainText, .commaSeparatedText, .text]
        panel.begin { [weak self] result in
            guard result == .OK else { return }
            Task { @MainActor in for url in panel.urls { await self?.importFile(url) } }
        }
    }
    func importFile(_ url: URL) async {
        guard url.isFileURL else { return }
        importing = true
        let access = url.startAccessingSecurityScopedResource()
        defer { if access { url.stopAccessingSecurityScopedResource() }; importing = false }
        do {
            let size = try url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
            guard size <= 5 * 1024 * 1024 else { throw ServiceError.message("文本文件不能超过 5 MB。") }
            let data = try Data(contentsOf: url)
            let text: String?
            if data.starts(with: [0xff, 0xfe]) || data.starts(with: [0xfe, 0xff]) { text = String(data: data, encoding: .utf16) }
            else if let value = String(data: data, encoding: .utf8) { text = value }
            else {
                let encoding = CFStringConvertEncodingToNSStringEncoding(CFStringEncoding(CFStringEncodings.GB_18030_2000.rawValue))
                text = String(data: data, encoding: String.Encoding(rawValue: encoding))
            }
            guard let text = text else { throw ServiceError.message("无法识别文件编码，请使用 UTF-8、UTF-16 或 GB18030。") }
            let response = try await post("api/import-file", ["name": url.lastPathComponent, "text": text])
            let result = try JSONSerialization.jsonObject(with: response) as? [String: Any]
            if let batch = result?["batch"] as? [String: Any], let id = batch["id"] as? String {
                selectedGroup = "batch:" + id; source = ""; search = ""
            }
            let duplicates = result?["duplicates"] as? Int ?? 0
            let rejected = result?["rejected_count"] as? Int ?? 0
            notice = "\(url.lastPathComponent)：\(result?["added"] as? Int ?? 0) 项已自动加入队列"
                + (duplicates > 0 ? "，\(duplicates) 个重复链接已合并" : "")
                + (rejected > 0 ? "，\(rejected) 个不支持的链接已跳过" : "")
            await refresh()
        } catch { alertMessage = error.localizedDescription }
    }
    func acceptDrop(_ providers: [NSItemProvider]) -> Bool {
        let items = providers.filter { $0.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) }
        for provider in items {
            provider.loadObject(ofClass: NSURL.self) { [weak self] item, _ in
                if let url = item as? URL { Task { @MainActor in await self?.importFile(url) } }
            }
        }
        return !items.isEmpty
    }
    func action(_ ids: [String], _ action: String, options: [String: String] = [:]) async {
        guard !ids.isEmpty else { return }
        do { _ = try await post("api/action", ["ids": ids, "action": action, "options": options]); await refresh() }
        catch { alertMessage = error.localizedDescription }
    }
    func loadFormats(_ task: MediaTask) async -> MediaTask? {
        guard let baseURL = baseURL, let token = sessionToken else { return nil }
        do {
            var request = URLRequest(url: baseURL.appendingPathComponent("api/task/" + task.id))
            request.setValue(token, forHTTPHeaderField: "X-Local-Token")
            let (data, response) = try await URLSession.shared.data(for: request)
            guard (response as? HTTPURLResponse)?.statusCode == 200 else {
                if !task.formats.isEmpty { return task }
                throw ServiceError.message("无法读取画质选项，请稍后重试。")
            }
            return try await Task.detached { try JSONDecoder().decode(MediaTask.self, from: data) }.value
        } catch { alertMessage = error.localizedDescription; return nil }
    }
    func removeBatch(_ batch: DownloadBatch, confirmed: Bool = false) async {
        do {
            let data = try await post("api/batches/remove", ["id": batch.id, "confirmed": confirmed])
            let result = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            if result?["requires_confirmation"] as? Bool == true {
                pendingBatchRemoval = BatchRemoval(id: batch.id, name: batch.name,
                                                   unfinished: result?["unfinished"] as? Int ?? 0)
            } else {
                if selectedGroup == "batch:" + batch.id { selectedGroup = "all" }
                notice = "已移除批次记录，视频和临时文件仍保留在原位置"
                await refresh()
            }
        } catch { alertMessage = error.localizedDescription }
    }
    func reveal(task: MediaTask? = nil, batch: DownloadBatch? = nil) async {
        do {
            var values: [String: Any] = [:]
            if let task = task { values["id"] = task.id }
            if let batch = batch { values["batch_id"] = batch.id }
            _ = try await post("api/reveal", values)
        } catch { alertMessage = error.localizedDescription }
    }
    func chooseDirectory() {
        let panel = NSOpenPanel(); panel.canChooseFiles = false; panel.canChooseDirectories = true
        panel.prompt = "选择下载目录"
        panel.begin { [weak self] result in
            guard result == .OK, let url = panel.url else { return }
            Task { @MainActor in await self?.saveSettings(["download_dir": url.path]) }
        }
    }
    func saveSettings(_ values: [String: Any]) async {
        do { _ = try await post("api/settings", values); notice = "设置已保存"; await refresh() }
        catch { alertMessage = error.localizedDescription }
    }
    func shutdown() {
        stopping = true
        launchTask?.cancel(); polling?.cancel(); pasteTask?.cancel()
        if let service = service, service.isRunning { service.terminate() }
    }
}
