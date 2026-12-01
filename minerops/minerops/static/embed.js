/* minerops widget for an existing monitoring page:
 *   <script src="http://<minerops-host>:8787/embed.js"></script>
 * Adds a floating panel with the AI switch, emergency stop, health score, success rate and faulty GPUs,
 * plus a link to the full dashboard. */
(function () {
  var base = (document.currentScript && document.currentScript.src || "").replace(/\/embed\.js.*$/, "");
  var box = document.createElement("div");
  box.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:99999;width:280px;max-width:calc(100vw - 32px);background:#1a1f28;color:#e6e9ef;" +
    "border:1px solid #2a313d;border-radius:10px;padding:12px;font:13px/1.45 system-ui,'PingFang SC','Microsoft YaHei',sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.3)";
  document.body.appendChild(box);
  var ov = null;
  function tok() { var t = ""; try { t = localStorage.getItem("mo_token") || "" } catch (e) {} if (!t) { t = prompt("minerops 管理令牌") || ""; try { localStorage.setItem("mo_token", t) } catch (e) {} } return t }
  function post(p, b) { return fetch(base + p, { method: "POST", headers: { "Content-Type": "application/json", "X-Admin-Token": tok() }, body: JSON.stringify(b) }).then(function (r) { if (r.status === 401) { try { localStorage.removeItem("mo_token") } catch (e) {} alert("令牌错误") } return r.json() }) }
  function pct(v) { return v == null ? "-" : Math.round(v * 100) + "%" }
  function draw(o) {
    ov = o;
    box.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px"><b>AI 自动运维</b>' +
      '<button id="mo-ai" style="border:0;border-radius:12px;padding:3px 10px;cursor:pointer;color:#fff;background:' + (o.ai_enabled ? "#1f9d55" : "#555") + '">' + (o.ai_enabled ? "已开启" : "已关闭") + "</button></div>" +
      "<div>健康评分 <b>" + (o.fleet_health == null ? "-" : o.fleet_health) + "</b> · 在线 " + o.rigs_online + "/" + o.rigs + "</div>" +
      "<div>修复成功率(7天) <b>" + pct(o.success_7d.incident_rate) + "</b> · 故障显卡 <b style='color:" + (o.faulty_gpus ? "#ff6b6b" : "#4cd38a") + "'>" + o.faulty_gpus + "</b></div>" +
      "<div>处理中 " + o.open_incidents + " · 待人工 " + o.escalated + " · 阶段 " + o.mode + "</div>" +
      (o.estop ? "<div style='color:#ff6b6b;font-weight:600'>紧急停止中</div>" : "") +
      '<div style="display:flex;gap:6px;margin-top:8px"><button id="mo-stop" style="flex:1;border:0;border-radius:8px;padding:6px;cursor:pointer;color:#fff;background:#d64545;font-weight:600">' +
      (o.estop ? "解除紧急停止" : "紧急停止") + '</button><a href="' + base + '/" target="_blank" style="flex:1;text-align:center;border-radius:8px;padding:6px;background:#2f6fdf;color:#fff;text-decoration:none">完整面板</a></div>';
    document.getElementById("mo-ai").onclick = function () { if (confirm(ov.ai_enabled ? "关闭 AI 自动运维？" : "开启 AI 自动运维？")) post("/api/ai", { enabled: !ov.ai_enabled }).then(draw) };
    document.getElementById("mo-stop").onclick = function () { if (confirm(ov.estop ? "解除紧急停止？" : "立即停止所有自动运维操作？")) post("/api/estop", { on: !ov.estop }).then(draw) };
  }
  function load() { fetch(base + "/api/overview").then(function (r) { return r.json() }).then(draw).catch(function () { box.textContent = "minerops 连接失败" }) }
  load(); setInterval(load, 20000);
})();
