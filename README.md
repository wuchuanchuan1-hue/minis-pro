# Minis Pro — 工作区文件夹删除修复 / Workspace folder delete fix

这是 [`3173270152/minis-pro`](https://github.com/3173270152/minis-pro) 的 fork，只做一件事：
修复 **在 App 里删除工作区文件夹“不生效”** 的问题（文件可以删，文件夹删了没反应／列表不刷新）。

This is a fork of [`3173270152/minis-pro`](https://github.com/3173270152/minis-pro) that fixes
**deleting a folder in the workspace file browser having no effect**.

上游仓库只分发二进制（Release 里的 `.ipa` / `.tipa`），没有源码，所以修复以**二进制补丁 + 重打包**的形式
提供：`tools/patch_minis.py` 对官方 build 60 的主可执行文件打 2 处、共 8 字节的指令补丁，然后重新签名、
重新打包成未签名 IPA。补丁可复现、可审计，除这两条指令外与官方包逐字节相同。

The upstream repo only ships binaries, so the fix is a **binary patch + repack**:
two 4-byte instruction patches (8 bytes total) applied to the official build-60 main executable,
then re-signed and repacked. Everything else stays byte-identical.

---

## 修复内容 / What is patched

删除（主修复）：

| # | 地址 / VA | 原始 / original | 修改 / patched | 作用 / effect |
|---|---|---|---|---|
| **A** | `0x100120068` | `mov x0,x23` (`0xAA1703E0`) | `bl 0x10013A148` (`0x94006838`) | 确认框**构造时**（item 还有值）把它复制到缓存区 |
| **B** | `0x100128D5C` | `b.ne 0x100128D7C` (`0x54000101`) | `bl 0x10013A184` (`0x9400450A`) | 确认按钮动作里 item 已被 SwiftUI 清成 nil 时，从缓存回填后继续删除 |
| **D1** | `0x1001FFACC` | `tbz w0,#0,0x1001FFB70` (`0x36000520`) | `b 0x1001FFB70` (`0x14000029`) | `MountedFolderCoordinator` 拒绝删除“挂载目录内”的条目（工作区就是 bind mount），该错误被上层吞掉 → 跳过拒绝 |
| **D2** | `0x1001FFB78` | `tbz w0,#0,0x1001FFCD8` (`0x36000B00`) | `b 0x1001FFCD8` (`0x14000058`) | 强制走 `NSFileManager removeItemAtURL:`，不走对本机无效的 `NSFileCoordinator` |
| **S** | `0x10017D658` | `stp x20,x19,[sp,#-0x20]!` (`0xA9BE4FF4`) | `bl 0x10013A1C4` (`0x97FEF2DB`) | `main` 入口注入：把 `-[UIAirDropActivity _activitySettingsImage]` 换成转调 `_activityImage`（系统原生 AirDrop 图标），再用 `imageWithCGImage:scale:6.0` 缩到 ~29pt，绕开 iOS 15.4.1 的 MobileIcons/CoreImage 崩溃 |
| **P** | `0x10013CE70` | `cbz x21,0x10013CDB8` (`0xB4FFFA55`) | `b 0x10013CDB8` (`0x17FFFFD2`) | 文件夹被预删除后第二次 `removeItem` 必然 ENOENT → 按成功收尾（云删除入队 + 日志 + 刷新） |

外加两段代码洞（都是 0 调用者的死代码）：`0x10013A148`（124 字节，cave A 缓存 item / cave B 回填）与 `0x10013A1C4`（447 字节，main 的 swizzle 跳板 + AirDrop 图标处理）。

图标（缓解分享面板崩溃）：

| 文件 | 规格 | 说明 |
|---|---|---|
| `AppIcon60x60@3x.png` | 180×180 | bundle 只有 @2x（120×120），@3x 机型会走 MobileIcons/CoreImage 缩放 |
| `AppIcon76x76@3x~ipad.png` | 228×228 | iPad 同上 |

图标由官方 1024×1024 `AlternateIcons/AppIcon-Light.png` 生成（与主图标逐像素一致）。

> **踩过的坑**：
> - `0x100128D5C` 直接改成 `b`（强行进入删除闭包）会在 iOS 15 上闪退——那时 item 是 nil，
>   `URL.appendingPathComponent` 桥接 `String` 时拿到野指针（PAC 失败，栈 `0x10013CD64`）。
>   正确做法是**从缓存回填**，不是绕过判空。
> - 只补 @3x 图标**不能**消除分享面板崩溃（系统仍走 `Assets.car` 并缩放），详见
>   [`docs/fix-workspace-folder-delete.md`](docs/fix-workspace-folder-delete.md) 的“已知限制”。

详细的逆向过程见 [`docs/fix-workspace-folder-delete.md`](docs/fix-workspace-folder-delete.md)。

---

## 用 GitHub 服务器编译（不需要 Mac）/ Build on GitHub's server

两种方式，都只跑 `tools/patch_minis.py`，产出未签名 IPA：

### 方式 A：本 fork 自带的 workflow（最简单）

1. Fork / push 本仓库到你自己的账号；
2. Actions → **Build fixed IPA** → Run workflow（可填 `source_ipa`，默认官方 build 60 下载地址）；
3. 跑完在 Artifacts / Releases 里拿 `MinisPro-folderfix-unsigned.ipa`。

### 方式 B：用 [`musnm/ios-ipa-builder`](https://github.com/musnm/ios-ipa-builder) 的 macOS 服务器

1. 把本 fork 的地址填进 `build-any.yml` 的 `repo`；
2. `kind` = `xcode`，`ref` = 你的分支，`app_name` = 你想起的名字；
3. 该 workflow 会在 GitHub 的 macOS 机器上 `xcodebuild archive`，
   而本项目 `builder/MinisFolderFix.xcodeproj` 的最后一个 Build Phase（Run Script）
   会下载官方 IPA、调用同一个 `tools/patch_minis.py`、并用打好的 `Minis.app` 替换构建产物，
   所以 archive 里打包出来的就是修好的 App，Release 里直接能下 `.ipa`。

> 为什么用一个“空壳 Xcode 工程”：那个编译服务器的流程是 `xcodebuild archive` → 取
> `Products/Applications/*.app` → 压成 `Payload/*.app` 的 IPA。把真正的 `Minis.app`
> 在 Build Phase 里替换进去，就能借它的 macOS 机器完成“编译＋打包”，不需要本地 Mac。

---

## 本地构建 / Local build

```sh
# 需要 python3；签名优先用 ldid，其次 codesign；都没有则输出未签名 IPA（巨魔/自签工具会重签）
python3 tools/patch_minis.py \
  --input  Minis-unsigned.ipa \
  --output MinisPro-folderfix-unsigned.ipa \
  --entitlements tools/entitlements.plist
```

脚本用 48 字节签名定位补丁点，**不依赖文件偏移**；签名缺失或有歧义会直接报错退出，
打完后会做字节审计（除补丁字外不允许任何差异）与整包 CRC 校验。

---

## 安装 / Install

| 文件 | 适用 |
|---|---|
| `MinisPro-folderfix-unsigned.ipa` | 未签名；TrollStore 直接装，或用自签工具（Sideloadly / AltStore / Feather 等）重签后装 |

- iOS 15+ / TrollStore：直接安装即可（包内 `entitlements.plist` 与原版一致）。
- 自签：用你自己的证书重签（bundle id 仍为 `com.openminis.app`，覆盖安装会保留数据）。
- 装之前建议先导出一次备份（Settings → Backup），覆盖安装不会删除会话与工作区。

---

## 校验 / Verify

```sh
shasum -a 256 MinisPro-folderfix-unsigned.ipa
python3 tools/verify_patch.py MinisPro-folderfix-unsigned.ipa     # 校验两条指令、签名、IPA 结构
```

`tools/verify_patch.py` 会打印两处补丁点的反汇编结果（应为 `b 0x100128d7c` 与 `b 0x10013cdb8`）。

---

## 兼容性 / Compatibility

- 补丁针对 **Minis Pro 1.8.0 build 60** 的主二进制，两个官方形态都已核对过：
  `Minis-unsigned.ipa` 内为 `76514e5152f668c4e4ee8b537e45072d`（无签名），
  加 ldid 签名后为 `ddf78b51daa76f3dea59343d284766d5`——两者 `__text` 完全相同，
  文件长度差 632,404 字节正好是 `LC_CODE_SIGNATURE` 的长度。
- 官方出新版本后，先用 `tools/patch_minis.py` 试跑：它会按签名匹配，匹配不到会明确报错，
  不会把错误地址改坏（此时需要重新定位这两个分支，见 docs）。
