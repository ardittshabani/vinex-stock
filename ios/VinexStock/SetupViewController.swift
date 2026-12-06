import UIKit

/// First start (or "Ndrysho serverin"): asks for the server address and checks it answers /healthz.
final class SetupViewController: UIViewController, UITextFieldDelegate {
    private let startError: String?
    private let field = UITextField()
    private let button = UIButton(type: .system)
    private let spinner = UIActivityIndicatorView(style: .medium)
    private let message = UILabel()

    init(error: String? = nil) {
        startError = error
        super.init(nibName: nil, bundle: nil)
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    override var preferredStatusBarStyle: UIStatusBarStyle { .lightContent }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = Theme.chrome

        let title = UILabel()
        title.text = "Vinex Stock"
        title.font = .systemFont(ofSize: 28, weight: .bold)
        title.textColor = .white

        let intro = UILabel()
        intro.text = "Shkruani adresën e serverit Vinex Stock, p.sh. vinex-stock.up.railway.app ose 192.168.1.20:5000 (kompjuteri i fabrikës, i nisur me VinexStock.exe --lan)."
        intro.font = .preferredFont(forTextStyle: .subheadline)
        intro.textColor = UIColor(white: 0.78, alpha: 1)
        intro.numberOfLines = 0

        field.placeholder = "Adresa e serverit"
        field.text = UserDefaults.standard.string(forKey: Server.key)
        field.keyboardType = .URL
        field.autocapitalizationType = .none
        field.autocorrectionType = .no
        field.spellCheckingType = .no
        field.textContentType = .URL
        field.returnKeyType = .go
        field.clearButtonMode = .whileEditing
        field.borderStyle = .roundedRect
        field.backgroundColor = .white
        field.textColor = .black
        field.font = .systemFont(ofSize: 17)
        field.delegate = self
        field.accessibilityLabel = "Adresa e serverit"
        field.heightAnchor.constraint(greaterThanOrEqualToConstant: 48).isActive = true

        button.setTitle("Lidhu", for: .normal)
        button.titleLabel?.font = .systemFont(ofSize: 17, weight: .semibold)
        button.setTitleColor(.white, for: .normal)
        button.backgroundColor = Theme.accent
        button.layer.cornerRadius = 8
        button.heightAnchor.constraint(equalToConstant: 50).isActive = true
        button.addTarget(self, action: #selector(connect), for: .touchUpInside)

        spinner.color = .white
        spinner.hidesWhenStopped = true

        message.font = .preferredFont(forTextStyle: .footnote)
        message.textColor = UIColor(red: 1, green: 0.62, blue: 0.58, alpha: 1)
        message.numberOfLines = 0
        message.text = startError

        let stack = UIStackView(arrangedSubviews: [title, intro, field, button, spinner, message])
        stack.axis = .vertical
        stack.spacing = 16
        stack.setCustomSpacing(8, after: title)
        stack.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(stack)
        let guide = view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            stack.topAnchor.constraint(equalTo: guide.topAnchor, constant: 48),
            stack.leadingAnchor.constraint(equalTo: guide.leadingAnchor, constant: 24),
            stack.trailingAnchor.constraint(equalTo: guide.trailingAnchor, constant: -24),
            stack.widthAnchor.constraint(lessThanOrEqualToConstant: 520),
        ])
    }

    func textFieldShouldReturn(_ textField: UITextField) -> Bool {
        connect()
        return true
    }

    @objc private func connect() {
        let candidates = Server.candidates(for: field.text ?? "")
        guard !candidates.isEmpty else {
            message.text = "Shkruani një adresë, p.sh. 192.168.1.20:5000"
            return
        }
        view.endEditing(true)
        message.text = nil
        button.isEnabled = false
        spinner.startAnimating()
        Task {
            let found = await firstAnswering(candidates)
            spinner.stopAnimating()
            button.isEnabled = true
            if let url = found {
                Server.save(url)
                AppDelegate.show(WebViewController(server: url))
            } else {
                message.text = "Serveri nuk u gjet në këtë adresë. Kontrolloni adresën, që Vinex Stock është i nisur dhe që telefoni është në të njëjtin rrjet. Nëse iPhone pyeti për rrjetin lokal, lejojeni dhe provoni përsëri."
            }
        }
    }

    private func firstAnswering(_ urls: [URL]) async -> URL? {
        for url in urls {
            var request = URLRequest(url: url.appendingPathComponent("healthz"))
            request.timeoutInterval = 6
            request.cachePolicy = .reloadIgnoringLocalCacheData
            if let (_, response) = try? await URLSession.shared.data(for: request),
               (response as? HTTPURLResponse)?.statusCode == 200 {
                return url
            }
        }
        return nil
    }
}
