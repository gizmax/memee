// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "MemeeApp",
    platforms: [.macOS(.v14)],
    targets: [
        .executableTarget(
            name: "MemeeApp",
            path: "Sources/MemeeApp"
        )
    ]
)
