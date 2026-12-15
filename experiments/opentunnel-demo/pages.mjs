const styles = `
*{box-sizing:border-box}
:root{color-scheme:dark;font:15px/1.6 "Segoe UI","Microsoft YaHei UI",system-ui,sans-serif;color:#f4f4f5;background:#0d0d10;--muted:#a1a1aa;--line:#2b2b32;--green:#65deb4}
body{margin:0}
main{max-width:800px;margin:auto;padding:38px 24px}
header,.row{display:flex;align-items:center;justify-content:space-between;gap:12px}
header{margin-bottom:44px}
.brand{display:flex;align-items:center;gap:10px;font-weight:650;letter-spacing:-.3px;font-size:17px}
.brand svg{width:30px;height:30px}
.pill{font-size:12px;color:#c7c7d0;border:1px solid #33333c;border-radius:20px;padding:3px 10px;white-space:nowrap}
h1,h2,p{margin:0}
h1{font-size:clamp(24px,4.4vw,32px);line-height:1.35;letter-spacing:-.6px;margin-bottom:9px}
h2{font-size:16px;font-weight:600}
p,footer,.dim{color:var(--muted);font-size:14px}
.panel{margin:24px 0 14px;border:1px solid var(--line);background:#17171b;border-radius:16px;padding:24px}
footer{font-size:13px;padding:4px 2px}
button{border:1px solid #38383f;cursor:pointer;background:#26262c;color:#fafafa;border-radius:9px;font:inherit;font-size:14px;font-weight:600;padding:10px 17px;white-space:nowrap}
button:hover{filter:brightness(1.18)}
button:focus-visible,a:focus-visible{outline:2px solid var(--green);outline-offset:3px}
button:disabled{opacity:.5;cursor:wait}
button.primary{background:#fafafa;color:#151518;border-color:#fafafa}
button.primary:hover{filter:brightness(.9)}
.live{color:var(--green)}
.dot:before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:currentColor;vertical-align:2px;margin-right:8px}
#state{font-weight:600}
#count{font:600 15px Consolas,monospace}
#info{margin:9px 0 20px}
#qr{width:224px;max-width:100%;display:block;margin:0 auto 18px;border-radius:12px;background:white;padding:5px;aspect-ratio:1}
.link{margin:8px 0 12px;background:#101013;border:1px solid #303037;padding:14px;border-radius:9px}
#address{font:14px/1.6 Consolas,monospace;color:#93c5fd;text-decoration:none;overflow-wrap:anywhere}
#address:hover{text-decoration:underline}
#hits{font-size:13px;color:var(--muted)}
#result{font-size:13px;margin-top:10px}
#stop{margin-top:18px}
.actions{border-top:1px solid var(--line);margin-top:20px}
[hidden]{display:none!important}
.mobile{max-width:540px}
.mobile header{margin-bottom:30px}
.mobile .panel{margin:21px 0 16px}
.metric{margin-top:21px}
.metric strong{font-size:27px;line-height:1.1;font-weight:600;letter-spacing:-.5px;font-variant-numeric:tabular-nums}
.track{margin:10px 0 6px;height:7px;border-radius:6px;background:#313138;overflow:hidden}
.track:before{display:block;content:"";height:100%;background:var(--green);width:65%;border-radius:6px}
.week:before{background:#95b5fa;width:38%}
.task{border-top:1px solid var(--line);margin-top:14px;padding-top:14px;font-size:14px}
.task span{font-size:13px}
.waiting{color:#e6bb7e}
.small{font-size:12px}
@media(max-width:520px){main{padding:24px 17px}header{margin-bottom:32px}.panel{padding:19px}.brand{font-size:16px}.row{gap:8px}button{padding:10px 14px}#address{font-size:13px}}
`

function page(title, badge, content, sample = false) {
  return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${title} · Switcher</title>
<style>${styles}</style>
</head>
<body><main class="${sample ? "mobile" : ""}">
<header><div class="brand">
<svg viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" fill="#fafafa" rx="9"/>
<path d="M7 12h17l-5-5M25 20H8l5 5" stroke="#151518" fill="none" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/></svg>
Switcher</div><span class="pill">${badge}</span></header>
${content}
</main>${sample ? "" : '<script src="/control.js"></script>'}</body></html>`
}

export const samplePage = page("手机访问测试", "固定示例 · 只读", `
<h1>已打开测试页</h1>
<p>以下是示例数据，未连接你的账号和会话。</p>
<section class="panel">
  <div class="row"><h2>剩余额度</h2><span class="pill">Plus 示例</span></div>
  <div class="metric"><div class="row">5 小时额度<strong>65%</strong></div>
    <div class="track"></div><p class="small">示例恢复时间　今天 18:30</p></div>
  <div class="metric"><div class="row">每周额度<strong>38%</strong></div>
    <div class="track week"></div><p class="small">示例恢复时间　周五 09:00</p></div>
</section>
<section class="panel">
  <div class="row"><h2>续跑任务</h2><span class="dim">3 项</span></div>
  <div class="row task">整理本周进度<span class="live dot">运行中</span></div>
  <div class="row task">更新使用说明<span class="waiting dot">等待中</span></div>
  <div class="row task">核对页面布局<span class="dim dot">已暂停</span></div>
</section>
<footer>连接测试期间可刷新此页。断开后，已加载的内容仍会留在屏幕上。</footer>`, true)

export const controlPage = page("外网连接测试", "本机控制台", `
<h1>用手机打开测试页</h1>
<p>开启后，请关闭手机 Wi-Fi，用移动网络扫码，或复制完整链接到手机浏览器。</p>
<section class="panel">
  <div class="row"><span class="dim dot" id="state" role="status">正在读取状态</span><span id="count"></span></div>
  <p id="info">正在连接本机测试程序…</p>
  <button class="primary" id="start" type="button" hidden>开始 10 分钟测试</button>
  <div id="share" hidden>
    <img id="qr" alt="扫码打开下方完整外网链接">
    <div class="row"><h2>完整外网链接</h2><span id="hits"></span></div>
    <div class="link"><a id="address" target="_blank" rel="noreferrer"></a></div>
    <button class="primary" id="copy" type="button">复制完整链接</button>
    <p id="result" role="status"></p>
  </div>
  <div class="actions" id="actions" hidden><button id="stop" type="button">断开连接</button></div>
</section>
<footer>拿到链接的人都能查看固定示例。测试通过 OpenTunnel 转发，10 分钟后自动断开。关闭网页不会停掉程序，提前结束请点「断开连接」或关闭 EXE 窗口。</footer>`)
