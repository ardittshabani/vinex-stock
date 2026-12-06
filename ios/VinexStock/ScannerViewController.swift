import AVFoundation
import UIKit

/// Native barcode / QR scanner (Code 128 labels, EAN, QR, Data Matrix ...). Unlike the camera in a web page it
/// also works when the server is plain http on the factory network. Calls `completion` once: the text, or nil.
final class ScannerViewController: UIViewController, AVCaptureMetadataOutputObjectsDelegate {
    private let session = AVCaptureSession()
    private var preview: AVCaptureVideoPreviewLayer?
    private var device: AVCaptureDevice?
    private var completion: ((String?) -> Void)?
    private let hint = UILabel()
    private let frameView = UIView()

    init(completion: @escaping (String?) -> Void) {
        self.completion = completion
        super.init(nibName: nil, bundle: nil)
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    override var preferredStatusBarStyle: UIStatusBarStyle { .lightContent }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .black
        title = "Skano barkodin"
        navigationItem.leftBarButtonItem = UIBarButtonItem(title: "Anulo", style: .plain, target: self, action: #selector(cancel))

        frameView.layer.borderColor = UIColor.white.withAlphaComponent(0.9).cgColor
        frameView.layer.borderWidth = 3
        frameView.layer.cornerRadius = 10
        frameView.isUserInteractionEnabled = false
        view.addSubview(frameView)

        hint.text = "Drejtojeni kamerën nga barkodi ose kodi QR."
        hint.textColor = .white
        hint.textAlignment = .center
        hint.numberOfLines = 0
        hint.font = .preferredFont(forTextStyle: .body)
        hint.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(hint)
        NSLayoutConstraint.activate([
            hint.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor, constant: 20),
            hint.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor, constant: -20),
            hint.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -28),
        ])

        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            configure()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video) { granted in
                DispatchQueue.main.async { granted ? self.configure() : self.denied() }
            }
        default:
            denied()
        }
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        preview?.frame = view.bounds
        let w = min(view.bounds.width - 48, 420)
        frameView.frame = CGRect(x: (view.bounds.width - w) / 2, y: view.bounds.midY - w * 0.32, width: w, height: w * 0.64)
    }

    override func viewDidDisappear(_ animated: Bool) {
        super.viewDidDisappear(animated)
        if completion != nil { finish(nil) }      // closed some other way: the page still gets its answer
    }

    private func configure() {
        let wanted: [AVMetadataObject.ObjectType] = [.code128, .ean13, .ean8, .upce, .code39, .code93, .itf14, .interleaved2of5, .qr, .dataMatrix, .pdf417, .aztec]
        guard let camera = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back) ?? AVCaptureDevice.default(for: .video),
              let input = try? AVCaptureDeviceInput(device: camera), session.canAddInput(input) else {
            hint.text = "Kamera nuk u gjet në këtë pajisje."
            return
        }
        device = camera
        session.addInput(input)
        let output = AVCaptureMetadataOutput()
        guard session.canAddOutput(output) else { return }
        session.addOutput(output)
        output.setMetadataObjectsDelegate(self, queue: .main)
        output.metadataObjectTypes = wanted.filter { output.availableMetadataObjectTypes.contains($0) }

        let layer = AVCaptureVideoPreviewLayer(session: session)
        layer.videoGravity = .resizeAspectFill
        layer.frame = view.bounds
        view.layer.insertSublayer(layer, at: 0)
        preview = layer

        if camera.hasTorch {
            navigationItem.rightBarButtonItem = UIBarButtonItem(title: "Drita", style: .plain, target: self, action: #selector(toggleTorch))
        }
        let s = session
        DispatchQueue.global(qos: .userInitiated).async { s.startRunning() }
    }

    private func denied() {
        hint.text = "Vinex Stock nuk ka leje për kamerën. Lejojeni te Cilësimet e iPhone → Vinex Stock → Kamera."
        let open = UIBarButtonItem(title: "Cilësimet", style: .plain, target: self, action: #selector(openSettings))
        navigationItem.rightBarButtonItem = open
    }

    func metadataOutput(_ output: AVCaptureMetadataOutput, didOutput metadataObjects: [AVMetadataObject], from connection: AVCaptureConnection) {
        guard let code = metadataObjects.compactMap({ ($0 as? AVMetadataMachineReadableCodeObject)?.stringValue }).first(where: { !$0.isEmpty }) else { return }
        finish(code)
    }

    @objc private func cancel() { finish(nil) }

    @objc private func toggleTorch() {
        guard let d = device, d.hasTorch, (try? d.lockForConfiguration()) != nil else { return }
        d.torchMode = d.torchMode == .on ? .off : .on
        d.unlockForConfiguration()
    }

    @objc private func openSettings() {
        if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
    }

    private func finish(_ value: String?) {
        guard let done = completion else { return }
        completion = nil
        let s = session
        DispatchQueue.global(qos: .userInitiated).async { if s.isRunning { s.stopRunning() } }
        if presentingViewController != nil, !isBeingDismissed {
            dismiss(animated: true) { done(value) }
        } else {
            done(value)
        }
    }
}
