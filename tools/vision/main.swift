// menuscan-vision: local, free image/PDF helpers for the menu pipeline.
//
// Subcommands (all print one JSON object to stdout):
//   meta    <image>                                  EXIF / TIFF / GPS / size / orientation
//   convert <image> <out.jpg> [--max N] [--quality Q] upright JPEG (metadata stripped)
//   ocr     <image> [--fast] [--no-correct] [--langs en-US,fr-FR] [--rotate up|right|down|left]
//           [--try-rotations]                        text lines + normalized boxes (top-left origin)
//   pdfinfo <file.pdf>                               page count, document attributes, per-page sizes
//   pdftext <file.pdf> <page>                        text-layer lines + boxes for one page (1-based)
//   pdfrender <file.pdf> <page> <out.jpg> [--max N] [--dpi D]
//   scene   <image>                                  Vision feature print (base64 float32) + mean colour
//                                                    of the outer 12% frame (table, lighting) and of the whole
//   places  <lat> <lon> <radius_m>                   Apple Maps points of interest (food / drink / hotel)
//                                                    near a coordinate. Network call to Apple; never cached here.
//   locality <lat> <lon>                             which city / admin area / country a coordinate is in
//                                                    (Apple reverse geocoding, English names). Network call.
//
// Boxes: x, y, w, h normalized 0..1 relative to the upright image / rendered page,
// origin top-left.

import CoreGraphics
import Foundation
import ImageIO
import MapKit
import CoreLocation
import PDFKit
import UniformTypeIdentifiers
import Vision

// MARK: - output helpers

func jsonSafe(_ v: Any) -> Any? {
    switch v {
    case let s as String: return s
    case let b as Bool: return b
    case let n as NSNumber: return n
    case let d as Date: return ISO8601DateFormatter().string(from: d)
    case let a as [Any]: return a.compactMap { jsonSafe($0) }
    case let m as [String: Any]:
        var out: [String: Any] = [:]
        for (k, val) in m { if let s = jsonSafe(val) { out[k] = s } }
        return out
    case let m as NSDictionary:
        var out: [String: Any] = [:]
        for (k, val) in m { if let s = jsonSafe(val) { out["\(k)"] = s } }
        return out
    default: return nil
    }
}

func emit(_ obj: [String: Any]) {
    let safe = jsonSafe(obj) ?? [:]
    let data = try! JSONSerialization.data(withJSONObject: safe, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write("\n".data(using: .utf8)!)
}

func fail(_ msg: String) -> Never {
    FileHandle.standardError.write(("menuscan-vision: " + msg + "\n").data(using: .utf8)!)
    exit(1)
}

func flag(_ args: [String], _ name: String) -> Bool { args.contains(name) }

func opt(_ args: [String], _ name: String) -> String? {
    guard let i = args.firstIndex(of: name), i + 1 < args.count else { return nil }
    return args[i + 1]
}

// MARK: - images

func imageSource(_ path: String) -> CGImageSource {
    guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil) else {
        fail("cannot open image \(path)")
    }
    return src
}

func pixelSize(_ src: CGImageSource) -> (Int, Int) {
    let p = CGImageSourceCopyPropertiesAtIndex(src, 0, nil) as? [CFString: Any] ?? [:]
    return (p[kCGImagePropertyPixelWidth] as? Int ?? 0, p[kCGImagePropertyPixelHeight] as? Int ?? 0)
}

/// Decode with the EXIF orientation applied, optionally downscaled.
func loadUpright(_ path: String, maxPixel: Int? = nil) -> CGImage {
    let src = imageSource(path)
    let (w, h) = pixelSize(src)
    let opts: [CFString: Any] = [
        kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true,
        kCGImageSourceThumbnailMaxPixelSize: maxPixel ?? max(w, h, 1),
        kCGImageSourceShouldCacheImmediately: true,
    ]
    guard let img = CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary) else {
        fail("cannot decode \(path)")
    }
    return img
}

func writeJPEG(_ img: CGImage, _ out: String, quality: Double) {
    let url = URL(fileURLWithPath: out)
    guard let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.jpeg.identifier as CFString, 1, nil)
    else { fail("cannot write \(out)") }
    CGImageDestinationAddImage(dest, img, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
    if !CGImageDestinationFinalize(dest) { fail("cannot finalize \(out)") }
}

/// Rotate a CGImage clockwise by quarter turns (0...3).
func rotated(_ img: CGImage, quarterTurns: Int) -> CGImage {
    let q = ((quarterTurns % 4) + 4) % 4
    if q == 0 { return img }
    let w = img.width, h = img.height
    let (ow, oh) = q % 2 == 1 ? (h, w) : (w, h)
    guard let ctx = CGContext(data: nil, width: ow, height: oh, bitsPerComponent: 8, bytesPerRow: 0,
                              space: CGColorSpace(name: CGColorSpace.sRGB)!,
                              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)
    else { fail("cannot rotate") }
    ctx.translateBy(x: CGFloat(ow) / 2, y: CGFloat(oh) / 2)
    ctx.rotate(by: -CGFloat(q) * .pi / 2)
    ctx.draw(img, in: CGRect(x: -CGFloat(w) / 2, y: -CGFloat(h) / 2, width: CGFloat(w), height: CGFloat(h)))
    guard let out = ctx.makeImage() else { fail("cannot rotate") }
    return out
}

func cmdMeta(_ args: [String]) {
    guard args.count >= 1 else { fail("meta <image>") }
    let src = imageSource(args[0])
    let props = CGImageSourceCopyPropertiesAtIndex(src, 0, nil) as? [String: Any] ?? [:]
    var out: [String: Any] = [:]
    out["width"] = props[kCGImagePropertyPixelWidth as String]
    out["height"] = props[kCGImagePropertyPixelHeight as String]
    out["orientation"] = props[kCGImagePropertyOrientation as String]
    out["type"] = CGImageSourceGetType(src) as String? ?? ""
    for key in ["{Exif}", "{TIFF}", "{GPS}", "{PNG}", "{IPTC}"] {
        if let d = props[key] { out[key.trimmingCharacters(in: CharacterSet(charactersIn: "{}")).lowercased()] = d }
    }
    emit(out)
}

func cmdConvert(_ args: [String]) {
    guard args.count >= 2 else { fail("convert <image> <out.jpg> [--max N] [--quality Q]") }
    let maxPixel = opt(args, "--max").flatMap { Int($0) }
    let quality = opt(args, "--quality").flatMap { Double($0) } ?? 0.85
    var img = loadUpright(args[0], maxPixel: maxPixel)
    if let r = opt(args, "--rotate").flatMap({ Int($0) }) { img = rotated(img, quarterTurns: r) }
    writeJPEG(img, args[1], quality: quality)
    emit(["width": img.width, "height": img.height, "out": args[1]])
}

// MARK: - OCR

let orientationNames: [(String, CGImagePropertyOrientation)] = [
    ("up", .up), ("right", .right), ("down", .down), ("left", .left),
]

func recognize(_ img: CGImage, orientation: CGImagePropertyOrientation, fast: Bool, correct: Bool,
               langs: [String]?, customWords: [String] = []) -> [[String: Any]] {
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = fast ? .fast : .accurate
    req.usesLanguageCorrection = correct
    if !customWords.isEmpty {
        req.customWords = customWords
    }
    if let langs = langs, !langs.isEmpty {
        req.recognitionLanguages = langs
    } else if #available(macOS 13.0, *) {
        req.automaticallyDetectsLanguage = true
    }
    let handler = VNImageRequestHandler(cgImage: img, orientation: orientation, options: [:])
    do { try handler.perform([req]) } catch { fail("vision: \(error)") }
    var lines: [[String: Any]] = []
    for obs in req.results ?? [] {
        guard let cand = obs.topCandidates(1).first else { continue }
        let b = obs.boundingBox  // normalized, origin bottom-left, in the oriented image space
        lines.append([
            "text": cand.string,
            "conf": (Double(cand.confidence) * 1000).rounded() / 1000,
            "x": (Double(b.minX) * 10000).rounded() / 10000,
            "y": (Double(1 - b.maxY) * 10000).rounded() / 10000,
            "w": (Double(b.width) * 10000).rounded() / 10000,
            "h": (Double(b.height) * 10000).rounded() / 10000,
        ])
    }
    return lines
}

func score(_ lines: [[String: Any]]) -> Double {
    lines.reduce(0.0) { acc, l in
        let t = (l["text"] as? String) ?? ""
        let c = (l["conf"] as? Double) ?? 0
        let letters = t.unicodeScalars.filter { CharacterSet.letters.contains($0) }.count
        return acc + Double(letters) * c
    }
}

func cmdOCR(_ args: [String]) {
    guard args.count >= 1 else { fail("ocr <image> [...]") }
    let fast = flag(args, "--fast")
    let correct = !flag(args, "--no-correct")
    let langs = opt(args, "--langs")?.split(separator: ",").map(String.init)
    let customWords: [String]
    if let cwPath = opt(args, "--custom-words"),
       let raw = try? String(contentsOfFile: cwPath, encoding: .utf8) {
        customWords = raw.split(whereSeparator: \.isNewline).map { String($0).trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    } else {
        customWords = []
    }
    let maxPixel = opt(args, "--max").flatMap { Int($0) }
    let img = loadUpright(args[0], maxPixel: maxPixel)
    var chosen = "up"
    var lines: [[String: Any]]
    if let r = opt(args, "--rotate"), let o = orientationNames.first(where: { $0.0 == r }) {
        chosen = r
        lines = recognize(img, orientation: o.1, fast: fast, correct: correct, langs: langs, customWords: customWords)
    } else if flag(args, "--try-rotations") {
        // Quick pass in every orientation, then an accurate pass in the best one.
        var best = ("up", -1.0)
        for (name, o) in orientationNames {
            let s = score(recognize(img, orientation: o, fast: true, correct: false, langs: langs))
            if s > best.1 { best = (name, s) }
        }
        chosen = best.0
        let o = orientationNames.first(where: { $0.0 == chosen })!.1
        lines = recognize(img, orientation: o, fast: fast, correct: correct, langs: langs, customWords: customWords)
    } else {
        lines = recognize(img, orientation: .up, fast: fast, correct: correct, langs: langs, customWords: customWords)
    }
    // Width/height reported in the orientation the boxes refer to.
    let swap = chosen == "right" || chosen == "left"
    emit([
        "width": swap ? img.height : img.width,
        "height": swap ? img.width : img.height,
        "rotation": chosen,
        "engine": fast ? "vision-fast" : "vision-accurate",
        "lines": lines,
    ])
}

// MARK: - PDF

func openPDF(_ path: String) -> PDFDocument {
    guard let doc = PDFDocument(url: URL(fileURLWithPath: path)) else { fail("cannot open pdf \(path)") }
    return doc
}

func cgPage(_ path: String, _ n: Int) -> CGPDFPage {
    guard let doc = CGPDFDocument(URL(fileURLWithPath: path) as CFURL), let p = doc.page(at: n) else {
        fail("no page \(n) in \(path)")
    }
    return p
}

/// Output size (points) of a page after its /Rotate is applied, and the transform from
/// PDF page space into that upright, bottom-left-origin space.
func uprightGeometry(_ page: CGPDFPage) -> (CGSize, CGAffineTransform) {
    let box = page.getBoxRect(.cropBox)
    let rot = ((Int(page.rotationAngle) % 360) + 360) % 360
    let size = rot % 180 == 0 ? box.size : CGSize(width: box.height, height: box.width)
    let t = page.getDrawingTransform(.cropBox, rect: CGRect(origin: .zero, size: size), rotate: 0,
                                     preserveAspectRatio: true)
    return (size, t)
}

func cmdPDFInfo(_ args: [String]) {
    guard args.count >= 1 else { fail("pdfinfo <file.pdf>") }
    let doc = openPDF(args[0])
    var pages: [[String: Any]] = []
    for i in 0..<doc.pageCount {
        guard let p = doc.page(at: i) else { continue }
        let (size, _) = uprightGeometry(cgPage(args[0], i + 1))
        let text = p.string ?? ""
        pages.append(["page": i + 1, "width_pt": Double(size.width), "height_pt": Double(size.height),
                      "rotation": p.rotation, "text_chars": text.count])
    }
    var attrs: [String: Any] = [:]
    for (k, v) in doc.documentAttributes ?? [:] { attrs["\(k)"] = v }
    emit(["pages": pages, "page_count": doc.pageCount, "attributes": attrs])
}

func cmdPDFText(_ args: [String]) {
    guard args.count >= 2, let n = Int(args[1]) else { fail("pdftext <file.pdf> <page>") }
    let doc = openPDF(args[0])
    guard let page = doc.page(at: n - 1) else { fail("no page \(n)") }
    let (size, t) = uprightGeometry(cgPage(args[0], n))
    var lines: [[String: Any]] = []
    if let sel = page.selection(for: page.bounds(for: .cropBox)) {
        for line in sel.selectionsByLine() {
            let text = (line.string ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if text.isEmpty { continue }
            let r = line.bounds(for: page).applying(t)
            func q(_ v: CGFloat) -> Double { (Double(v) * 10000).rounded() / 10000 }
            lines.append([
                "text": text, "conf": 1.0,
                "x": q(r.minX / size.width), "y": q(1 - r.maxY / size.height),
                "w": q(r.width / size.width), "h": q(r.height / size.height),
            ])
        }
    }
    emit(["page": n, "width_pt": Double(size.width), "height_pt": Double(size.height),
          "engine": "pdfkit", "lines": lines])
}

func cmdPDFRender(_ args: [String]) {
    guard args.count >= 3, let n = Int(args[1]) else { fail("pdfrender <file.pdf> <page> <out.jpg>") }
    let page = cgPage(args[0], n)
    let (size, t) = uprightGeometry(page)
    let maxPixel = Double(opt(args, "--max").flatMap { Int($0) } ?? 3000)
    let dpi = Double(opt(args, "--dpi").flatMap { Int($0) } ?? 300)
    let scale = min(dpi / 72.0, maxPixel / Double(max(size.width, size.height)))
    let w = Int((Double(size.width) * scale).rounded()), h = Int((Double(size.height) * scale).rounded())
    guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                              space: CGColorSpace(name: CGColorSpace.sRGB)!,
                              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)
    else { fail("cannot create context") }
    ctx.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
    ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
    ctx.interpolationQuality = .high
    ctx.scaleBy(x: CGFloat(scale), y: CGFloat(scale))
    ctx.concatenate(t)
    ctx.clip(to: page.getBoxRect(.cropBox))
    ctx.drawPDFPage(page)
    guard let img = ctx.makeImage() else { fail("render failed") }
    writeJPEG(img, args[2], quality: Double(opt(args, "--quality") ?? "") ?? 0.88)
    emit(["page": n, "width": w, "height": h, "out": args[2]])
}

// MARK: - scene (is this the same table / room / light?)

func cmdScene(_ args: [String]) {
    guard let path = args.first else { fail("usage: scene <image>") }
    let img = loadUpright(path, maxPixel: 512)
    let req = VNGenerateImageFeaturePrintRequest()
    do { try VNImageRequestHandler(cgImage: img, options: [:]).perform([req]) } catch { fail("featureprint: \(error)") }
    guard let fp = req.results?.first else { fail("no feature print") }
    let w = img.width, h = img.height
    guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4,
                              space: CGColorSpaceCreateDeviceRGB(),
                              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { fail("context") }
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
    let px = ctx.data!.bindMemory(to: UInt8.self, capacity: w * h * 4)
    var border = [Double](repeating: 0, count: 3), all = [Double](repeating: 0, count: 3)
    var nb = 0.0
    let bw = Int(Double(w) * 0.12), bh = Int(Double(h) * 0.12)
    for y in 0..<h {
        for x in 0..<w {
            let i = (y * w + x) * 4
            let edge = x < bw || x >= w - bw || y < bh || y >= h - bh
            for c in 0..<3 {
                all[c] += Double(px[i + c])
                if edge { border[c] += Double(px[i + c]) }
            }
            if edge { nb += 1 }
        }
    }
    let n = Double(w * h)
    emit(["elements": fp.elementCount, "element_type": fp.elementType == .float ? "float" : "double",
          "featureprint": fp.data.base64EncodedString(),
          "border_rgb": border.map { ($0 / max(nb, 1) * 10).rounded() / 10 },
          "mean_rgb": all.map { ($0 / n * 10).rounded() / 10 }])
}

// MARK: - places (what is at this spot?)

func cmdPlaces(_ args: [String]) {
    guard args.count >= 3, let lat = Double(args[0]), let lon = Double(args[1]), let radius = Double(args[2]) else {
        fail("usage: places <lat> <lon> <radius_m>")
    }
    let here = CLLocation(latitude: lat, longitude: lon)
    let req = MKLocalPointsOfInterestRequest(center: here.coordinate, radius: radius)
    req.pointOfInterestFilter = MKPointOfInterestFilter(including: [
        .restaurant, .nightlife, .cafe, .bakery, .brewery, .winery, .foodMarket, .hotel, .distillery])
    var out: [String: Any] = [:]
    let done = DispatchSemaphore(value: 0)
    MKLocalSearch(request: req).start { resp, err in
        if let err = err as? MKError, err.code == .placemarkNotFound {
            out = ["ok": true, "places": [] as [Any]]           // searched, nothing there
        } else if let err = err {
            out = ["ok": false, "error": "\(err)"]
        } else if let items = resp?.mapItems {
            out = ["ok": true, "places": items.compactMap { it -> [String: Any]? in
                let loc: CLLocation
                if #available(macOS 26.0, *) {
                    loc = it.location
                } else {
                    guard let ploc = it.placemark.location else { return nil }
                    loc = ploc
                }
                return ["name": it.name ?? "", "category": it.pointOfInterestCategory?.rawValue ?? "",
                        "distance_m": Int(loc.distance(from: here).rounded()),
                        "lat": loc.coordinate.latitude, "lon": loc.coordinate.longitude,
                        "url": it.url?.absoluteString ?? ""]
            }.sorted { ($0["distance_m"] as! Int) < ($1["distance_m"] as! Int) }]
        } else {
            out = ["ok": false, "error": "no response"]          // not the same as "nothing nearby"
        }
        done.signal()
    }
    let deadline = Date().addingTimeInterval(30)
    while done.wait(timeout: .now() + 0.05) == .timedOut {
        RunLoop.main.run(until: Date().addingTimeInterval(0.05))
        if Date() > deadline { out = ["ok": false, "error": "timeout"]; break }
    }
    emit(out)
}

// MARK: - locality (which city is this spot in?)

func cmdLocality(_ args: [String]) {
    guard args.count >= 2, let lat = Double(args[0]), let lon = Double(args[1]) else {
        fail("usage: locality <lat> <lon>")
    }
    var out: [String: Any] = [:]
    let done = DispatchSemaphore(value: 0)
    // CLGeocoder is deprecated since macOS 26, but its replacement (MKReverseGeocodingRequest) gives display strings
    // that mix levels ("City of Westminster, London"); the placemark keeps them apart. Names in English, so a city
    // is spelled the same whatever the Mac's language. Apple's locality is sometimes a ward (Shinjuku, not Tokyo):
    // all levels are returned and the caller decides.
    CLGeocoder().reverseGeocodeLocation(CLLocation(latitude: lat, longitude: lon),
                                        preferredLocale: Locale(identifier: "en_US")) { marks, err in
        if let p = marks?.first {
            out = ["ok": true, "found": true, "locality": p.locality ?? "", "sub_locality": p.subLocality ?? "",
                   "admin_area": p.administrativeArea ?? "", "sub_admin_area": p.subAdministrativeArea ?? "",
                   "country": p.country ?? "", "country_code": p.isoCountryCode ?? ""]
        } else if let e = err as? CLError, e.code == .geocodeFoundNoResult {
            out = ["ok": true, "found": false]                   // asked; nothing there (open sea)
        } else {
            out = ["ok": false, "error": err.map { "\($0)" } ?? "no response"]
        }
        done.signal()
    }
    let deadline = Date().addingTimeInterval(30)
    while done.wait(timeout: .now() + 0.05) == .timedOut {
        RunLoop.main.run(until: Date().addingTimeInterval(0.05))
        if Date() > deadline { out = ["ok": false, "error": "timeout"]; break }
    }
    emit(out)
}

// MARK: - main

let argv = Array(CommandLine.arguments.dropFirst())
guard let cmd = argv.first else {
    fail("usage: menuscan-vision meta|convert|ocr|pdfinfo|pdftext|pdfrender|scene|places|locality ...")
}
let rest = Array(argv.dropFirst())
switch cmd {
case "meta": cmdMeta(rest)
case "convert": cmdConvert(rest)
case "ocr": cmdOCR(rest)
case "pdfinfo": cmdPDFInfo(rest)
case "pdftext": cmdPDFText(rest)
case "pdfrender": cmdPDFRender(rest)
case "scene": cmdScene(rest)
case "places": cmdPlaces(rest)
case "locality": cmdLocality(rest)
default: fail("unknown command \(cmd)")
}
