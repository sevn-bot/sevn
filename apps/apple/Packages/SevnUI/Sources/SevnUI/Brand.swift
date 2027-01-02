import SwiftUI
#if os(iOS)
import UIKit
#endif

/// Brand tokens imported from the legacy brand styles (MIT, same owner; W0.3).
public enum SevnBrand {
    public static let primary = Color(red: 0x5F / 255, green: 0xB1 / 255, blue: 0xF7 / 255)
    public static let primaryDark = Color(red: 0x2A / 255, green: 0x7F / 255, blue: 0xC6 / 255)
    public static let primaryPale = Color(red: 0xD6 / 255, green: 0xEC / 255, blue: 0xFF / 255)
    public static let accent = Color(red: 0xFF / 255, green: 0x3B / 255, blue: 0x3B / 255)
    public static let success = Color(red: 0x6A / 255, green: 0x9C / 255, blue: 0x78 / 255)
    public static let warning = Color(red: 0xC8 / 255, green: 0x9A / 255, blue: 0x52 / 255)
#if os(iOS)
    // System semantic colours keep the phone app consistent with its native lists,
    // forms and navigation bars in both light and dark mode. The Mac keeps its fixed
    // dark brand palette below.
    public static let surface = Color(uiColor: UIColor.secondarySystemGroupedBackground)
    // tertiarySystemGroupedBackground equals systemGroupedBackground in light mode,
    // which made assistant bubbles and lane cards invisible against the page.
    public static let surfaceRaised = Color(uiColor: UIColor { traits in
        if traits.userInterfaceStyle == .dark {
            return .tertiarySystemGroupedBackground
        }
        return .secondarySystemGroupedBackground
    })
    public static let page = Color(uiColor: UIColor.systemGroupedBackground)
    public static let bodyText = Color(uiColor: UIColor.label)
    public static let mutedText = Color(uiColor: UIColor.secondaryLabel)
    public static let onAccent = Color.white
#else
    public static let surface = Color(red: 0x18 / 255, green: 0x15 / 255, blue: 0x13 / 255)
    public static let surfaceRaised = Color(red: 0x26 / 255, green: 0x21 / 255, blue: 0x1D / 255)
    public static let page = Color(red: 0x0C / 255, green: 0x0A / 255, blue: 0x09 / 255)
    public static let bodyText = Color(red: 0xEC / 255, green: 0xE7 / 255, blue: 0xE1 / 255)
    public static let mutedText = Color(red: 0x94 / 255, green: 0x8B / 255, blue: 0x80 / 255)
    public static let onAccent = Color(red: 0xEC / 255, green: 0xE7 / 255, blue: 0xE1 / 255)
#endif

    public enum Spacing {
        public static let xs: CGFloat = 4
        public static let sm: CGFloat = 8
        public static let md: CGFloat = 12
        public static let lg: CGFloat = 16
        public static let xl: CGFloat = 24
    }

    public enum Radius {
        public static let md: CGFloat = 6
        public static let lg: CGFloat = 8
        public static let xl: CGFloat = 12
    }
}
