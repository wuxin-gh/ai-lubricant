import {
  IconArrowUpRight,
  IconBrandApple,
  IconBrandAndroid,
  IconBrandWindows,
  IconDeviceMobile,
} from "@tabler/icons-react";
import { useTranslation } from "react-i18next";

// 安装包提交进市场仓库的 clients/ 目录，走 raw 直链下载；国内走 Gitee，备用走 GitHub。
//
// 为什么不用 release：Gitee 的镜像同步走 git fetch，只搬 git 数据，而 release 附件存在
// GitHub 的对象存储里、不属于 git 对象，永远同步不过来。安装包直接提交进仓库就落在 git 里，
// 同步时原生带走——发版只需推 GitHub，Gitee 侧不用碰。
//
// 两个源都给：Gitee 同步（不论自动排期还是手动点强制同步）都可能滞后于 GitHub，
// 这段窗口期里 Gitee raw 会 404。因此每个平台都带一条 GitHub 备用链接，
// 主链接没同步到时用户仍能下到包，不至于卡在下载页。
// 换版本只改下面 clients 里的文件名；旧版本文件按需从仓库里删。
const GITEE_OWNER = "xiongrun";
const GITEE_REPO = "ai-lubricant-marketplace";
const GITEE_BRANCH = "main";
const GITHUB_OWNER = "wuxin-gh";
const GITHUB_REPO = "ai-lubricant-marketplace";
const GITHUB_BRANCH = "main";
const CLIENT_DIR = "clients";

const giteeRaw = (file: string) =>
  `https://gitee.com/${GITEE_OWNER}/${GITEE_REPO}/raw/${GITEE_BRANCH}/${CLIENT_DIR}/${file}`;

const githubRaw = (file: string) =>
  `https://github.com/${GITHUB_OWNER}/${GITHUB_REPO}/raw/${GITHUB_BRANCH}/${CLIENT_DIR}/${file}`;

const IOS_APP_STORE_URL = "https://apps.apple.com/cn/app/monkeycode%E7%BC%96%E7%A8%8B%E5%8A%A9%E6%89%8B/id6777423440";

type IconType = typeof IconBrandWindows;

type Client = {
  name: string;
  key: string;
  icon: IconType;
  // 有 file 的平台走 raw 直链（Gitee 主 + GitHub 备）；iOS 只能走 App Store，href 直接给死。
  file?: string;
  href?: string;
};

const clients: Client[] = [
  { name: "Windows", key: "windows", icon: IconBrandWindows, file: "ai-lubricant-windows-x64.exe" },
  { name: "macOS", key: "macos", icon: IconBrandApple, file: "ai-lubricant-macos-arm64.dmg" },
  { name: "Android", key: "android", icon: IconBrandAndroid, file: "ai-lubricant-android.apk" },
  // iOS 只能走 App Store，没有可直链的安装包，因此没有备用源。
  { name: "iOS", key: "ios", icon: IconDeviceMobile, href: IOS_APP_STORE_URL },
];

const Downloads = () => {
  const { t } = useTranslation();

  return (
    <section className="w-full px-6 py-16 sm:px-10 md:py-24" id="downloads">
      <div className="mx-auto flex w-full max-w-[1200px] flex-col gap-6 rounded-[32px] border border-border/70 bg-primary px-6 py-10 text-background shadow-[0_24px_80px_rgba(249,115,22,0.2)] sm:px-10">
        <div className="mx-auto max-w-2xl text-center">
          <p className="mb-3 text-sm font-medium uppercase tracking-[0.2em] text-background/70">
            Client Apps
          </p>
          <h2 className="text-balance text-2xl font-bold text-center md:text-4xl">
            {t("welcomeHome.downloads.title")}
          </h2>
          <p className="mt-4 text-sm leading-7 text-background/75 sm:text-base">
            {t("welcomeHome.downloads.description")}
          </p>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4 mt-6 md:mt-10">
          {clients.map((client) => {
            const primaryHref = client.href ?? giteeRaw(client.file!);
            const fallbackHref = client.file ? githubRaw(client.file) : undefined;
            return (
              // 卡片是 div 而不是 a：备用源要单独成链接，嵌套 a 是非法 HTML。
              <div
                key={client.name}
                className="group flex h-full flex-col justify-between rounded-2xl border border-background/20 bg-background/8 p-5 transition-all duration-200 hover:-translate-y-1 hover:border-background/40 hover:bg-background/12"
              >
                <a
                  href={primaryHref}
                  target="_blank"
                  rel="noreferrer"
                  className="flex items-center gap-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-background/60"
                >
                  <div className="size-12 rounded-lg bg-background/10 text-background flex items-center justify-center shrink-0">
                    <client.icon className="size-7" />
                  </div>
                  <div className="min-w-0">
                    <h3 className="text-lg font-semibold leading-none">{client.name}</h3>
                    <p className="text-sm text-background/70 mt-2 leading-relaxed">
                      {t(`welcomeHome.downloads.clients.${client.key}`)}
                    </p>
                  </div>
                </a>
                <div className="mt-5 border-t border-background/15 pt-3">
                  <a
                    href={primaryHref}
                    target="_blank"
                    rel="noreferrer"
                    className="flex items-center justify-between text-sm font-medium text-background focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-background/60"
                  >
                    <span>{t("welcomeHome.downloads.action")}</span>
                    <IconArrowUpRight className="size-4 text-background/60 transition-transform group-hover:translate-x-0.5 group-hover:-translate-y-0.5" />
                  </a>
                  {fallbackHref ? (
                    <a
                      href={fallbackHref}
                      target="_blank"
                      rel="noreferrer"
                      className="mt-2 inline-block text-xs text-background/55 underline decoration-background/30 underline-offset-2 transition-colors hover:text-background/80 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-background/60"
                    >
                      {t("welcomeHome.downloads.fallback")}
                    </a>
                  ) : null}
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </section>
  );
};

export default Downloads;
