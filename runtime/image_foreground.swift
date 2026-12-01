import Foundation
import Vision
import CoreImage
import ImageIO
import UniformTypeIdentifiers

enum MaskError: Error { case invalidImage, noForeground, encoding }

func removeBackground() throws {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard let source = CGImageSourceCreateWithData(data as CFData, nil),
          let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
          let w = properties[kCGImagePropertyPixelWidth] as? Int, let h = properties[kCGImagePropertyPixelHeight] as? Int,
          w > 0, h > 0, w <= 16384, h <= 16384, w*h <= 16777216,
          let input = CGImageSourceCreateImageAtIndex(source, 0, nil) else { throw MaskError.invalidImage }
    let handler = VNImageRequestHandler(cgImage: input)
    let request = VNGenerateForegroundInstanceMaskRequest()
    try handler.perform([request])
    guard let found = request.results?.first, !found.allInstances.isEmpty else { throw MaskError.noForeground }
    let pixels = try found.generateMaskedImage(ofInstances: found.allInstances, from: handler, croppedToInstancesExtent: false)
    let image = CIImage(cvPixelBuffer: pixels)
    let space = CGColorSpace(name: CGColorSpace.sRGB)!
    guard let result = CIContext().pngRepresentation(of: image, format: .RGBA8, colorSpace: space) else { throw MaskError.encoding }
    FileHandle.standardOutput.write(result)
}
do { try removeBackground() }
catch {
    FileHandle.standardError.write(Data(String(describing:error).utf8))
    exit(1)
}
