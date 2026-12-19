# MoviePilot-Plugins

个人维护的 MoviePilot V3 / V2 第三方插件仓库。V3 是当前推荐安装路径，V2 实现继续保留，互不覆盖。

## 插件列表

| 插件 | V3 | V2 | 说明 |
| --- | --- | --- | --- |
| [NodeSeek签到（过盾版）](plugins.v3/nodeseekcheckin/README.md) | `plugins.v3/nodeseekcheckin` | [V2 文档](plugins.v2/nodeseekcheckin/README.md) | NodeSeek 每日签到，直连被 Cloudflare 拦截时自动用浏览器过盾或 FlareSolverr |
| [Oyunfor 礼品卡购买](plugins.v3/oyunforgiftcard/README.md) | `plugins.v3/oyunforgiftcard` | [V2 文档](plugins.v2/oyunforgiftcard/README.md) | 土耳其区 App Store 礼品卡购买，默认演练模式，支持余额、银行卡或币安补差额 |

## 安装

1. 打开 MoviePilot → **插件** → **插件市场** → 右上角设置，在仓库地址中追加一行：

   ```
   https://github.com/dagenduizhanga/MoviePilot-Plugins
   ```

   也可以用环境变量：在 `PLUGIN_MARKET` 里追加这个地址（多个地址用英文逗号分隔）。
2. MoviePilot V3 会从 `package.v3.json` 读取插件并安装 `plugins.v3/<插件ID小写>/`；V2 会继续从 `package.v2.json` 读取 `plugins.v2/<插件ID小写>/`。不要把 V2 目录复制到 V3 宿主的内部插件目录。
3. 如果之前装过已停更的 `NodeSeek论坛签到`（madrays/nodeseeksign），请先停用或卸载，避免重复签到。
4. Oyunfor 请先设置 `OYUNFOR_SECRET`；插件默认开启演练模式，不会扣款。NodeSeek 和 Oyunfor 的 V3 依赖由各自目录的 `pyproject.toml` 声明。

## 目录结构

```
plugins.v3/<插件ID小写>/   插件源码（MoviePilot V3）
package.v3.json           V3 插件市场索引
plugins.v2/<插件ID小写>/   插件源码（MoviePilot V2，保留原实现）
package.v2.json           V2 插件市场索引
icons/                    插件图标
tests/                    V2 宿主测试
tests_offline/            不需要 MoviePilot 宿主的离线测试
tests/v3/                 V3 兼容性静态/离线测试
```

V3 入口使用 `app.sdk.plugin._PluginBase`、`app.sdk.config.settings`、`app.sdk.events`、`app.sdk.logging` 和 `app.sdk.scheduler`。V2 目录未修改。

## 免责声明

插件仅用于在自己的账号上完成签到或购买，请自行评估是否符合目标站点的使用规则，风险自负。
