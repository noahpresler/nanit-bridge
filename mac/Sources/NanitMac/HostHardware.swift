import Foundation
import IOKit.ps

enum HostHardware {
    /// True when this Mac has an internal battery, so closing the lid would pause the bridge.
    /// Lets the preview renderer draw both wordings.
    nonisolated(unsafe) static var isLaptopOverride: Bool?

    static var isLaptop: Bool {
        if let isLaptopOverride { return isLaptopOverride }
        guard let info = IOPSCopyPowerSourcesInfo()?.takeRetainedValue(),
              let list = IOPSCopyPowerSourcesList(info)?.takeRetainedValue() as? [CFTypeRef] else { return false }
        return list.contains { source in
            let desc = IOPSGetPowerSourceDescription(info, source)?.takeUnretainedValue() as? [String: Any]
            return (desc?[kIOPSTypeKey] as? String) == kIOPSInternalBatteryType
        }
    }
}
