// Placeholder app used only as a build vehicle.
//
// The real payload is produced by the "ReplaceWithPatchedMinis" build phase
// (see MinisFolderFix.xcodeproj/project.pbxproj): it downloads the official
// Minis Pro build-60 IPA, applies tools/patch_minis.py, and copies the patched
// Minis.app over the product of this target.  The archive therefore contains
// the patched Minis.app and the packaging step of the CI workflow turns it into
// Payload/Minis.app inside an unsigned IPA.

import SwiftUI

@main
struct MinisFolderFixApp: App {
    var body: some Scene {
        WindowGroup {
            Text("MinisFolderFix build vehicle")
        }
    }
}
