<picture>
  <source media="(max-width: 600px)" srcset="docs/assets/cover-compact.svg">
  <img src="docs/assets/cover.svg" alt="拾片 · 社区版，原生 macOS 视频下载器">
</picture>

# 拾片 · 社区版

把视频链接和片单整理成一个本地下载队列。选画质、分批保存，实时查看下载速度和进度。

**macOS 14+** · **SwiftUI / AppKit** · **仅限非商业使用**

[快速开始](#快速开始) · [支持的链接](#支持的链接) · [许可与署名](#许可与署名)

## 快速开始

运行需要 macOS 14 或更新版本，以及可用的 `/usr/bin/python3`、`yt-dlp` 和 `ffmpeg`。安装包不内置这些工具；应用会在 `/opt/homebrew/bin`、`/usr/local/bin` 和系统目录查找下载工具。

### 下载安装包

在 [v0.1.0 发布页](https://github.com/HChen-7419/shipian-community/releases/tag/v0.1.0) 下载 Apple 芯片版 `.dmg`，打开后将「拾片社区版」拖到「应用程序」。此安装包仅使用本地 ad hoc 签名，未经 Apple 公证，macOS 可能拦截；遇到这种情况，建议从源码构建。Intel Mac 请使用源码构建方式。

### 从源码构建

准备可用的 Swift 编译器，在仓库目录运行：

```sh
/usr/bin/python3 scripts/build_macos.py
open "dist/拾片社区版.app"
```

打开应用后，粘贴链接并解析，再选择可用格式开始下载。也可以从「导入文件」选择 TXT、CSV 或 Markdown；每份片单创建一个独立批次，去重后自动排队下载。

![拾片社区版的批次列表、下载速度和进度](docs/assets/workspace.png)

*社区版原生界面，截图使用演示任务。*

## 支持的链接

- **Wikimedia Commons**：在文件介绍页打开「原始文件」，粘贴 `upload.wikimedia.org` 上不带查询参数的 `.webm`、`.mp4` 或 `.ogv` 原始文件地址。文件介绍页和转码预览链接不支持。
- **MDN 示例视频**：可用 [Flower MP4](https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4) 或 [Flower WebM](https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.webm) 试跑。

Commons 也可用 [Test-webM 原始文件](https://upload.wikimedia.org/wikipedia/commons/3/3d/Test-webM.webm) 试跑。该视频由 MIZ Babelsberg 创作，采用 [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) 许可。[素材介绍页](https://commons.wikimedia.org/wiki/File:Test-webM.webm)

画质和格式取决于源文件，不会凭空增加可选画质。社区版不支持账户登录、导入 Cookies 或访问受保护的视频。请只下载你有权保存的内容，并遵守各素材自己的署名与使用条件。

## 本地数据

任务和设置存放在 `~/Library/Application Support/local.shipian.community/`，默认下载目录为 `~/Downloads/拾片社区版/`。社区版不会读取或迁移其他版本的资料库。原生界面在本机连接下载引擎，媒体请求由本机发送给来源站点。

## 许可与署名

**原作者：HenryChan** · **原仓库：[HChen-7419/shipian-community](https://github.com/HChen-7419/shipian-community)**

仅限非商业使用。按 [许可证](LICENSE) 的条件可以修改和再分发。再分发必须保留原作者署名、原仓库链接、[署名文件](NOTICE)、许可证及「拾片」品牌名；修改版可以加后缀，并须明确标注「非官方修改版」。

---

<div align="center">
  <p><strong>保持好奇 無限进步</strong></p>
  <p>Built with intention. Refined through use.</p>
</div>
