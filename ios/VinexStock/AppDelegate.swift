import UIKit

/// Vinex Stock for iPhone and iPad: a native shell around the Vinex Stock web app running on the factory
/// server (Railway, or the PC with VinexStock.exe --lan). The app adds a native barcode scanner, AirPrint,
/// downloads to the share sheet, and remembers the server address.
@main
final class AppDelegate: UIResponder, UIApplicationDelegate {
    var window: UIWindow?

    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?) -> Bool {
        let window = UIWindow(frame: UIScreen.main.bounds)
        window.backgroundColor = Theme.chrome
        self.window = window
        AppDelegate.showStart()
        window.makeKeyAndVisible()
        return true
    }

    /// The web app when a server is saved, else the screen that asks for it.
    static func showStart(error: String? = nil) {
        if error == nil, let url = Server.url {
            show(WebViewController(server: url))
        } else {
            show(SetupViewController(error: error))
        }
    }

    static func show(_ controller: UIViewController) {
        guard let window = (UIApplication.shared.delegate as? AppDelegate)?.window else { return }
        window.rootViewController = controller
        UIView.transition(with: window, duration: 0.25, options: .transitionCrossDissolve, animations: nil)
    }
}

enum Theme {
    static let chrome = UIColor(red: 0x11 / 255, green: 0x13 / 255, blue: 0x1a / 255, alpha: 1)
    static let accent = UIColor(red: 0x1b / 255, green: 0x6b / 255, blue: 0x3f / 255, alpha: 1)
}

/// The server address, kept in UserDefaults. Also editable in the iPhone Settings app (Settings.bundle), and
/// settable at launch with `-serverURL http://...` (used by the simulator check in CI).
enum Server {
    static let key = "serverURL"

    static var url: URL? {
        guard let text = UserDefaults.standard.string(forKey: key) else { return nil }
        return candidates(for: text).first
    }

    static func save(_ url: URL) {
        UserDefaults.standard.set(url.absoluteString, forKey: key)
    }

    static func forget() {
        UserDefaults.standard.removeObject(forKey: key)
    }

    /// What the person typed, as addresses to try: with a scheme as written; without one, https first, then http
    /// (a PC on the factory network usually has no certificate).
    static func candidates(for text: String) -> [URL] {
        var t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        while t.hasSuffix("/") { t.removeLast() }
        guard !t.isEmpty, !t.contains(" ") else { return [] }
        let lower = t.lowercased()
        let raw = (lower.hasPrefix("http://") || lower.hasPrefix("https://")) ? [t] : ["https://" + t, "http://" + t]
        return raw.compactMap { s in
            guard let u = URL(string: s), let host = u.host, !host.isEmpty else { return nil }
            return u
        }
    }
}
