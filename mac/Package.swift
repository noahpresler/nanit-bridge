// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "NanitMac",
    platforms: [
        .macOS(.v14),
    ],
    products: [
        .library(name: "NanitMacCore", targets: ["NanitMacCore"]),
        .executable(name: "NanitMac", targets: ["NanitMac"]),
    ],
    dependencies: [
        .package(url: "https://github.com/sparkle-project/Sparkle", from: "2.6.0"),
    ],
    targets: [
        .target(
            name: "NanitMacCore",
            path: "Sources/NanitMacCore"
        ),
        .executableTarget(
            name: "NanitMac",
            dependencies: [
                "NanitMacCore",
                .product(name: "Sparkle", package: "Sparkle"),
            ],
            path: "Sources/NanitMac",
            resources: [
                .copy("Resources/Fonts"),
                .copy("Resources/player.html"),
            ]
        ),
        .testTarget(
            name: "NanitMacCoreTests",
            dependencies: ["NanitMacCore"],
            path: "Tests/NanitMacCoreTests"
        ),
    ]
)
