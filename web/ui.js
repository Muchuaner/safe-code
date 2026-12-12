/* 主窗口的展示辅助：只读取 app.js 与 native.js 已写入的文字，设置 data 属性和提示文字。
   不调用原生桥接，也不改变任何业务状态。 */
(() => {
  "use strict";

  // 状态标签的色调由原生代码写入的状态文字决定。
  const tones = [
    ["warn", /失败|异常|错误|需要|不可用|待检查|部分锁定|暂停|阻断|过期|开发模式/],
    ["busy", /中…|中\.\.\.|正在|检测中|安装中|部署中|启动中|连接中|重连中|读取中/],
    ["ok", /已就绪|已安装|已启用|已启动|已连接|已登录|已锁定|运行中|守护中|已开启/],
  ];
  const toneOf = (text) => (tones.find(([, pattern]) => pattern.test(text)) || ["neutral"])[0];
  const watch = (element, update) => {
    update();
    new MutationObserver(update).observe(element, { childList: true, characterData: true, subtree: true });
  };
  for (const badge of document.querySelectorAll(".status-badge"))
    watch(badge, () => (badge.dataset.tone = toneOf(badge.textContent.trim())));

  // 按钮文字只是在复述状态时（例如「已启用」），从操作行中隐藏，状态由标签显示。
  for (const button of document.querySelectorAll("[data-hide-when]")) {
    const pattern = new RegExp(button.dataset.hideWhen);
    watch(button, () => button.toggleAttribute("data-redundant", pattern.test(button.textContent.trim())));
  }

  // 导航中的部署进度与页脚「完成数 / 总数」保持一致。
  const status = document.getElementById("overall-status");
  const navBadge = document.querySelector("[data-deploy-progress]");
  if (status && navBadge)
    watch(status, () => {
      const text = status.textContent.trim();
      const complete = /全部配置完成/.test(text);
      const match = text.match(/(\d+)\s*\/\s*(\d+)/);
      navBadge.hidden = !complete && !match;
      navBadge.textContent = complete ? "完成" : match ? match[1] + "/" + match[2] : "";
      navBadge.dataset.complete = String(complete);
    });

  // 步骤说明与日志单行显示，完整内容放在提示文字里。
  const steps = document.getElementById("steps");
  if (steps)
    watch(steps, () => {
      for (const line of steps.querySelectorAll(".step-copy p")) {
        const text = line.textContent.trim();
        if (line.title !== text) line.title = text;
      }
    });
})();
