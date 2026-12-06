import UIKit
import WebKit

/// The Vinex Stock web app from the saved server, plus what a browser on iOS can't do well:
///  - `vinexScan`   native camera scanner, answers the page with the scanned text (or null)
///  - `vinexPrint`  AirPrint of a print window (labels, catalogue, purchase order)
///  - `vinexServer` back to the server address screen
///  - downloads (CSV, Excel, backups) go to the share sheet (Files, Mail, AirDrop ...)
///  - pages opened in a new window (print windows, certificates) open in a sheet with Close / Print / Share
final class WebViewController: UIViewController, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private let server: URL
    private var webView: WKWebView!
    private var popups: [PopupViewController] = []
    private var downloads: [ObjectIdentifier: URL] = [:]
    private let errorView = UIStackView()
    private let errorLabel = UILabel()
    private let progress = UIProgressView(progressViewStyle: .bar)
    private var progressObservation: NSKeyValueObservation?

    init(server: URL) {
        self.server = server
        super.init(nibName: nil, bundle: nil)
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    override var preferredStatusBarStyle: UIStatusBarStyle { .lightContent }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = Theme.chrome

        let content = WKUserContentController()
        let bridge = Bridge(owner: self)
        content.addScriptMessageHandler(bridge, contentWorld: .page, name: "vinexScan")
        content.add(bridge, name: "vinexPrint")
        content.add(bridge, name: "vinexServer")
        content.add(bridge, name: "vinexLog")
        // page errors go to the device log ("VinexJS ..."), read by the simulator check in CI
        content.addUserScript(WKUserScript(source: """
            (function () {
              const log = m => { try { window.webkit.messageHandlers.vinexLog.postMessage(String(m)); } catch (e) {} };
              window.addEventListener('error', e => log('error: ' + e.message + ' at ' + e.filename + ':' + e.lineno));
              window.addEventListener('unhandledrejection', e => log('rejection: ' + ((e.reason && (e.reason.stack || e.reason.message)) || e.reason)));
              window.addEventListener('load', () => setTimeout(() => {
                const login = document.getElementById('login'), view = document.getElementById('view');
                log('loaded: sign-in shown=' + !!(login && !login.hidden) + ', page=' + ((view && view.innerText) || '').slice(0, 80).replace(/\\s+/g, ' '));
              }, 3000));
            })();
            """, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        let config = WKWebViewConfiguration()
        config.userContentController = content
        config.allowsInlineMediaPlayback = true
        config.applicationNameForUserAgent = "VinexStockiOS/1.0"
        config.websiteDataStore = .default()          // the sign-in cookie survives restarts

        webView = WKWebView(frame: .zero, configuration: config)
        #if DEBUG
        if #available(iOS 16.4, *) { webView.isInspectable = true }   // Safari -> Develop on a Mac
        #endif
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = false
        webView.isOpaque = false
        webView.backgroundColor = Theme.chrome
        webView.scrollView.contentInsetAdjustmentBehavior = .never
        webView.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(webView)

        progress.progressTintColor = Theme.accent
        progress.trackTintColor = .clear
        progress.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(progress)

        let guide = view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            webView.topAnchor.constraint(equalTo: guide.topAnchor),
            webView.bottomAnchor.constraint(equalTo: guide.bottomAnchor),
            webView.leadingAnchor.constraint(equalTo: guide.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: guide.trailingAnchor),
            progress.topAnchor.constraint(equalTo: guide.topAnchor),
            progress.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            progress.trailingAnchor.constraint(equalTo: view.trailingAnchor),
        ])
        progressObservation = webView.observe(\.estimatedProgress, options: [.new]) { [weak self] wv, _ in
            self?.progress.setProgress(Float(wv.estimatedProgress), animated: true)
            self?.progress.isHidden = wv.estimatedProgress >= 1
        }

        buildErrorView()
        webView.load(URLRequest(url: server))
    }

    // MARK: - messages from the page

    fileprivate func scan(reply: @escaping (Any?, String?) -> Void) {
        let scanner = ScannerViewController { code in reply(code, nil) }
        let nav = UINavigationController(rootViewController: scanner)
        nav.modalPresentationStyle = .fullScreen
        nav.navigationBar.barStyle = .black
        nav.navigationBar.tintColor = .white
        topPresenter().present(nav, animated: true)
    }

    fileprivate func print(from sender: WKWebView?, body: Any) {
        if (body as? String) == "popup", let popup = popups.last {
            popup.printPage()
        } else if let sender = sender {
            Printing.print(sender, from: nil, in: self)
        }
    }

    fileprivate func changeServer() {
        AppDelegate.show(SetupViewController())
    }

    // MARK: - navigation

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if action.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        // links to other sites (e.g. a supplier's web page) open in Safari, the app stays on the server
        if let url = action.request.url, action.targetFrame?.isMainFrame == true, webView === self.webView,
           ["http", "https"].contains(url.scheme?.lowercased() ?? ""), url.host != server.host {
            UIApplication.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        if let url = action.request.url, ["mailto", "tel"].contains(url.scheme?.lowercased() ?? "") {
            UIApplication.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        let disposition = (response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition") ?? ""
        if disposition.lowercased().hasPrefix("attachment") || !response.canShowMIMEType {
            decisionHandler(.download)
        } else {
            decisionHandler(.allow)
        }
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        if webView === self.webView { errorView.isHidden = true }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        showLoadError(error, in: webView)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        showLoadError(error, in: webView)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        webView.reload()
    }

    private func showLoadError(_ error: Error, in webView: WKWebView) {
        let ns = error as NSError
        // a cancelled load or a navigation turned into a download is not an error
        if ns.code == NSURLErrorCancelled || (ns.domain == "WebKitErrorDomain" && ns.code == 102) { return }
        guard webView === self.webView else { return }
        errorLabel.text = "Serveri \(server.host ?? "") nuk u arrit.\n\(ns.localizedDescription)"
        errorView.isHidden = false
    }

    private func buildErrorView() {
        errorLabel.textColor = .white
        errorLabel.numberOfLines = 0
        errorLabel.textAlignment = .center
        errorLabel.font = .preferredFont(forTextStyle: .body)

        let retry = UIButton(type: .system)
        retry.setTitle("Provo përsëri", for: .normal)
        retry.titleLabel?.font = .systemFont(ofSize: 17, weight: .semibold)
        retry.setTitleColor(.white, for: .normal)
        retry.backgroundColor = Theme.accent
        retry.layer.cornerRadius = 8
        retry.heightAnchor.constraint(equalToConstant: 50).isActive = true
        retry.addAction(UIAction { [weak self] _ in
            guard let self = self else { return }
            self.errorView.isHidden = true
            if self.webView.url == nil { self.webView.load(URLRequest(url: self.server)) } else { self.webView.reload() }
        }, for: .touchUpInside)

        let change = UIButton(type: .system)
        change.setTitle("Ndrysho serverin", for: .normal)
        change.setTitleColor(UIColor(white: 0.85, alpha: 1), for: .normal)
        change.heightAnchor.constraint(equalToConstant: 44).isActive = true
        change.addAction(UIAction { [weak self] _ in self?.changeServer() }, for: .touchUpInside)

        [errorLabel, retry, change].forEach { errorView.addArrangedSubview($0) }
        errorView.axis = .vertical
        errorView.spacing = 16
        errorView.isLayoutMarginsRelativeArrangement = true
        errorView.layoutMargins = UIEdgeInsets(top: 24, left: 24, bottom: 24, right: 24)
        errorView.backgroundColor = Theme.chrome
        errorView.isHidden = true
        errorView.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(errorView)
        NSLayoutConstraint.activate([
            errorView.centerYAnchor.constraint(equalTo: view.centerYAnchor),
            errorView.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor),
            errorView.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor),
        ])
    }

    // MARK: - new windows, alerts

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        let child = WKWebView(frame: .zero, configuration: configuration)   // must use this configuration
        child.navigationDelegate = self
        child.uiDelegate = self
        let popup = PopupViewController(webView: child) { [weak self] closed in
            self?.popups.removeAll { $0 === closed }
        }
        popups.append(popup)
        let nav = UINavigationController(rootViewController: popup)
        nav.modalPresentationStyle = .pageSheet
        topPresenter().present(nav, animated: true)
        return child
    }

    func webViewDidClose(_ webView: WKWebView) {
        popups.first { $0.webView === webView }?.close()
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler() })
        presentOrSkip(alert) { completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "Anulo", style: .cancel) { _ in completionHandler(false) })
        alert.addAction(UIAlertAction(title: "Po", style: .default) { _ in completionHandler(true) })
        presentOrSkip(alert) { completionHandler(false) }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let alert = UIAlertController(title: nil, message: prompt, preferredStyle: .alert)
        alert.addTextField { $0.text = defaultText }
        alert.addAction(UIAlertAction(title: "Anulo", style: .cancel) { _ in completionHandler(nil) })
        alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler(alert.textFields?.first?.text) })
        presentOrSkip(alert) { completionHandler(nil) }
    }

    // MARK: - downloads -> share sheet

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping (URL?) -> Void) {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let name = suggestedFilename.isEmpty ? "vinex-stock" : suggestedFilename
        let destination = folder.appendingPathComponent(name)
        downloads[ObjectIdentifier(download)] = destination
        completionHandler(destination)
    }

    func downloadDidFinish(_ download: WKDownload) {
        guard let file = downloads.removeValue(forKey: ObjectIdentifier(download)) else { return }
        let share = UIActivityViewController(activityItems: [file], applicationActivities: nil)
        share.popoverPresentationController?.sourceView = view
        share.popoverPresentationController?.sourceRect = CGRect(x: view.bounds.midX, y: view.bounds.midY, width: 1, height: 1)
        topPresenter().present(share, animated: true)
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        downloads.removeValue(forKey: ObjectIdentifier(download))
        let alert = UIAlertController(title: "Shkarkimi dështoi", message: error.localizedDescription, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "OK", style: .default))
        presentOrSkip(alert) {}
    }

    // MARK: - helpers

    private func topPresenter() -> UIViewController {
        var top: UIViewController = self
        while let next = top.presentedViewController, !next.isBeingDismissed { top = next }
        return top
    }

    private func presentOrSkip(_ alert: UIAlertController, otherwise: @escaping () -> Void) {
        let top = topPresenter()
        if top is UIAlertController { otherwise(); return }
        top.present(alert, animated: true)
    }
}

/// Holds the page's message handlers without the content controller keeping the web view controller alive.
private final class Bridge: NSObject, WKScriptMessageHandler, WKScriptMessageHandlerWithReply {
    weak var owner: WebViewController?

    init(owner: WebViewController) { self.owner = owner }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard message.name == "vinexScan", let owner = owner else { replyHandler(nil, nil); return }
        owner.scan(reply: replyHandler)
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        switch message.name {
        case "vinexPrint": owner?.print(from: message.webView, body: message.body)
        case "vinexServer": owner?.changeServer()
        case "vinexLog": NSLog("VinexJS %@", String(describing: message.body))
        default: break
        }
    }
}

enum Printing {
    static func print(_ webView: WKWebView, from item: UIBarButtonItem?, in controller: UIViewController) {
        let info = UIPrintInfo(dictionary: nil)
        info.outputType = .general
        info.jobName = webView.title?.isEmpty == false ? webView.title! : "Vinex Stock"
        let printer = UIPrintInteractionController.shared
        printer.printInfo = info
        printer.printFormatter = webView.viewPrintFormatter()
        if let item = item {
            printer.present(from: item, animated: true)
        } else if UIDevice.current.userInterfaceIdiom == .pad {
            let v = controller.view!
            printer.present(from: CGRect(x: v.bounds.midX, y: v.bounds.midY, width: 1, height: 1), in: v, animated: true)
        } else {
            printer.present(animated: true)
        }
    }
}

/// A page opened in a new window: a print window written by the app (labels, catalogue, purchase order)
/// or a file such as a mill certificate. Close, AirPrint and Share.
final class PopupViewController: UIViewController {
    let webView: WKWebView
    private let onClose: (PopupViewController) -> Void
    private var printItem: UIBarButtonItem!

    init(webView: WKWebView, onClose: @escaping (PopupViewController) -> Void) {
        self.webView = webView
        self.onClose = onClose
        super.init(nibName: nil, bundle: nil)
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    override func loadView() { view = webView }

    override func viewDidLoad() {
        super.viewDidLoad()
        webView.backgroundColor = .white
        navigationItem.leftBarButtonItem = UIBarButtonItem(title: "Mbyll", style: .done, target: self, action: #selector(close))
        printItem = UIBarButtonItem(title: "Printo", style: .plain, target: self, action: #selector(printTapped))
        let share = UIBarButtonItem(barButtonSystemItem: .action, target: self, action: #selector(shareTapped))
        navigationItem.rightBarButtonItems = [printItem, share]
    }

    override func viewDidDisappear(_ animated: Bool) {
        super.viewDidDisappear(animated)
        if isBeingDismissed || navigationController?.isBeingDismissed == true { onClose(self) }
    }

    func printPage() {
        // the page asks to print as soon as it is written; wait until the sheet is on screen
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { [weak self] in
            guard let self = self else { return }
            Printing.print(self.webView, from: self.printItem, in: self)
        }
    }

    @objc private func printTapped() { Printing.print(webView, from: printItem, in: self) }

    @objc private func shareTapped() {
        var items: [Any] = []
        if let url = webView.url, url.scheme?.hasPrefix("http") == true { items.append(url) }
        items.append(webView.viewPrintFormatter())
        let share = UIActivityViewController(activityItems: items, applicationActivities: nil)
        share.popoverPresentationController?.barButtonItem = navigationItem.rightBarButtonItems?.last
        present(share, animated: true)
    }

    @objc func close() {
        onClose(self)
        dismiss(animated: true)
    }
}
