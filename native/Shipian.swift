import AppKit
import SwiftUI

final class ApplicationDelegate: NSObject, NSApplicationDelegate {
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    func applicationWillTerminate(_ notification: Notification) {
        MainActor.assumeIsolated { AppModel.shared.shutdown() }
    }
}

@main
struct ShipianApplication: App {
    @NSApplicationDelegateAdaptor(ApplicationDelegate.self) private var delegate
    @StateObject private var model = AppModel.shared
    var body: some Scene {
        WindowGroup("拾片 · 社区版") {
            WorkspaceView().environmentObject(model)
                .frame(minWidth: 1040, minHeight: 640).task { model.start() }
        }
        .defaultSize(width: 1320, height: 820)
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("导入文本文件…") { model.chooseFiles() }.keyboardShortcut("o")
                Button("粘贴并解析") {
                    model.linkText = NSPasteboard.general.string(forType: .string) ?? ""
                    Task { await model.addLinks() }
                }.keyboardShortcut("v", modifiers: [.command, .shift])
            }
        }
        Settings { PreferencesView().environmentObject(model) }
    }
}
