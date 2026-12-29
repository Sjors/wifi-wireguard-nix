// Run as the desktop user. The proxy credentials and portal URL arrive on a
// private pipe, never in the menu, process arguments, log or browser history.
import AppKit
import Network
import WebKit

struct Session: Decodable {
    let url: URL
    let port: UInt16
    let password: String
}

guard getuid() != 0, let line = readLine(),
      let session = try? JSONDecoder().decode(Session.self, from: Data(line.utf8)),
      let port = NWEndpoint.Port(rawValue: session.port) else {
    fputs("No active captive portal. Check WireGuard status and try again.\n", stderr)
    exit(1)
}

class Portal: NSObject, NSWindowDelegate, WKNavigationDelegate {
    let session: Session
    init(_ session: Session) { self.session = session }

    func windowWillClose(_ notification: Notification) {
        NSApp.terminate(nil)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let target = action.request.url
        let permitted = target?.scheme == session.url.scheme &&
            target?.host == session.url.host && target?.port == session.url.port
        decisionHandler(permitted ? .allow : .cancel)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = Portal(session)
let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 850, height: 680),
                      styleMask: [.titled, .closable, .resizable],
                      backing: .buffered, defer: false)
window.delegate = delegate
window.title = "Portal  ·  \(session.url.scheme!)://\(session.url.host!)  ·  Close to end session"
var proxy = ProxyConfiguration(socksv5Proxy: .hostPort(host: "127.0.0.1", port: port))
proxy.allowFailover = false
proxy.applyCredential(username: "portal", password: session.password)
let config = WKWebViewConfiguration()
config.websiteDataStore = .nonPersistent()
config.websiteDataStore.proxyConfigurations = [proxy]
let view = WKWebView(frame: .zero, configuration: config)
view.navigationDelegate = delegate
window.contentView = view
window.center()
window.makeKeyAndOrderFront(nil)
app.activate(ignoringOtherApps: true)
view.load(URLRequest(url: session.url))
DispatchQueue.global().async {
    while readLine() != nil {}
    DispatchQueue.main.async { NSApp.terminate(nil) }
}
app.run()
