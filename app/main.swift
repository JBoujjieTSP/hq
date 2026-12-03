// HQ.app: a native Mac window around the local HQ hub (http://localhost:8800), with no browser.
// The hub keeps running from launchd as before; this app is only the window. Build with ./build.sh.
import AppKit
import WebKit

let HUB = URL(string: "http://localhost:8800/")!

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var retry: Timer?

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()                       // keeps the login cookie between launches
        cfg.mediaTypesRequiringUserActionForPlayback = []       // let spoken replies play
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        web = WKWebView(frame: .zero, configuration: cfg)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.setValue(false, forKey: "drawsBackground")
        web.allowsBackForwardNavigationGestures = false

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1440, height: 900),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        window.title = "HQ"
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden
        window.backgroundColor = NSColor(red: 0.01, green: 0.03, blue: 0.05, alpha: 1)
        window.appearance = NSAppearance(named: .darkAqua)
        window.contentView = web
        window.minSize = NSSize(width: 720, height: 520)
        window.center()
        window.setFrameAutosaveName("HQMain")                   // remembers size and position
        window.makeKeyAndOrderFront(nil)
        window.makeFirstResponder(web)                          // so the page knows it is the active window
        NSApp.activate(ignoringOtherApps: true)
        web.load(URLRequest(url: HUB, cachePolicy: .reloadIgnoringLocalCacheData))
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { true }

    // Hub not reachable (e.g. right after login): show a holding screen and retry every 3 s.
    func webView(_ w: WKWebView, didFailProvisionalNavigation n: WKNavigation!, withError e: Error) { offline() }
    func webView(_ w: WKWebView, didFail n: WKNavigation!, withError e: Error) { offline() }
    func offline() {
        web.loadHTMLString("""
        <body style="margin:0;height:100vh;display:grid;place-items:center;background:#02070d;color:#6aa7b3;
        font:600 15px -apple-system;letter-spacing:.08em;text-transform:uppercase">
        <div style="text-align:center"><div style="font-size:28px;color:#3ff2ff;letter-spacing:.4em;margin-bottom:14px">H.Q.</div>
        Waiting for the HQ hub on this Mac…<br><span style="font-size:12px;opacity:.7">it starts at login · retrying</span></div></body>
        """, baseURL: nil)
        retry?.invalidate()
        retry = Timer.scheduledTimer(withTimeInterval: 3, repeats: false) { [weak self] _ in self?.web.load(URLRequest(url: HUB)) }
    }

    // Links that open a new window (project dashboards, allowance links) go to the default browser.
    func webView(_ w: WKWebView, createWebViewWith c: WKWebViewConfiguration, for a: WKNavigationAction,
                 windowFeatures f: WKWindowFeatures) -> WKWebView? {
        if let u = a.request.url { NSWorkspace.shared.open(u) }
        return nil
    }
    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler h: @escaping (WKNavigationActionPolicy) -> Void) {
        if let u = a.request.url, let host = u.host, a.navigationType == .linkActivated,
           !(host == "localhost" || host == "127.0.0.1") {
            NSWorkspace.shared.open(u); return h(.cancel)
        }
        h(.allow)
    }

    // Microphone for push-to-talk: only the local hub may use it (macOS still asks you once).
    func webView(_ w: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame f: WKFrameInfo,
                 type: WKMediaCaptureType, decisionHandler h: @escaping (WKPermissionDecision) -> Void) {
        h(origin.host == "localhost" || origin.host == "127.0.0.1" ? .grant : .deny)
    }

    func buildMenu() {
        let main = NSMenu()
        let app = NSMenu()
        app.addItem(withTitle: "About HQ", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        app.addItem(.separator())
        app.addItem(withTitle: "Hide HQ", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        app.addItem(withTitle: "Quit HQ", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let edit = NSMenu(title: "Edit")   // needed so ⌘C / ⌘V / ⌘A work in the text boxes
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        edit.addItem(.separator())
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        let view = NSMenu(title: "View")
        view.addItem(withTitle: "Reload", action: #selector(reload), keyEquivalent: "r")
        view.addItem(withTitle: "Toggle Full Screen", action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
            .keyEquivalentModifierMask = [.command, .control]
        let win = NSMenu(title: "Window")
        win.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        win.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        for m in [app, edit, view, win] {
            let item = NSMenuItem(); item.submenu = m; main.addItem(item)
        }
        NSApp.mainMenu = main
        NSApp.windowsMenu = win
    }
    @objc func reload() { web.load(URLRequest(url: HUB, cachePolicy: .reloadIgnoringLocalCacheData)) }   // ⌘R always fetches the latest hub page
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
