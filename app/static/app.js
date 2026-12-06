/* Copy button, on-demand remote pictures, and the 5-second refresh of the inbox list. */
(function () {
  "use strict";

  function $(id) { return document.getElementById(id); }

  document.addEventListener("click", function (ev) {
    var button = ev.target.closest("[data-copy]");
    if (!button) return;
    var text = button.getAttribute("data-copy");
    var done = function () {
      var old = button.textContent;
      button.textContent = "已复制";
      setTimeout(function () { button.textContent = old; }, 1500);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, function () { window.prompt("复制下面的地址", text); });
    } else {
      window.prompt("复制下面的地址", text);
    }
  });

  var load = $("load-images");
  if (load) {
    load.addEventListener("click", function () {
      var pending = document.querySelectorAll(".body img[data-remote]");
      Array.prototype.forEach.call(pending, function (img) {
        img.src = img.getAttribute("data-remote");
        img.removeAttribute("data-remote");
      });
      load.parentNode.removeChild(load);
    });
  }

  // links inside a mail always open a new tab, without telling the target where the visitor came from
  Array.prototype.forEach.call(document.querySelectorAll(".body a"), function (a) {
    a.target = "_blank";
    a.rel = "noopener noreferrer nofollow";
  });

  var data = $("data");
  if (!data) return;
  var name = data.getAttribute("data-name");
  var last = parseInt(data.getAttribute("data-last"), 10) || 0;
  var table = $("messages").querySelector("tbody");
  var empty = $("empty"), count = $("count"), status = $("status");
  var FORWARD = {1: "已转发", 2: "未转发（已达限额）", 3: "转发失败"};
  var known = {};
  Array.prototype.forEach.call(table.querySelectorAll("tr.msg"), function (tr) { known[tr.id] = true; });

  function cell(cls, text) {
    var td = document.createElement("td");
    td.className = cls;
    td.textContent = text;
    return td;
  }

  function rowFor(m) {
    var tr = document.createElement("tr");
    tr.id = "m-" + m.id;
    tr.className = "msg fresh";
    tr.appendChild(cell("time", m.time));
    var from = cell("from", m.from_name || m.from_addr);
    from.title = m.from_addr;
    tr.appendChild(from);
    var td = document.createElement("td");
    td.className = "subject";
    var a = document.createElement("a");
    a.href = "/" + name + "/" + m.id;
    a.textContent = m.subject || "(无主题)";
    td.appendChild(a);
    if (m.n_attachments) {
      var clip = document.createElement("span");
      clip.className = "fwd";
      clip.textContent = "含附件";
      td.appendChild(clip);
    }
    if (m.spam) {
      var spam = document.createElement("span");
      spam.className = "fwd";
      spam.textContent = "被判为垃圾邮件";
      td.appendChild(spam);
    }
    if (FORWARD[m.forwarded]) {
      var fwd = document.createElement("span");
      fwd.className = "fwd";
      fwd.textContent = FORWARD[m.forwarded];
      td.appendChild(fwd);
    }
    tr.appendChild(td);
    return tr;
  }

  function tick() {
    fetch("/api/" + name + "/messages?after=" + last, {headers: {"Accept": "application/json"}})
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (d) {
        var fresh = d.messages.filter(function (m) { return !known["m-" + m.id]; });
        fresh.forEach(function (m) {
          known["m-" + m.id] = true;
          table.insertBefore(rowFor(m), table.firstChild);
          if (m.id > last) last = m.id;
        });
        empty.hidden = d.total > 0;
        count.textContent = d.total;
        if (status) status.textContent = "自动刷新中 · " + new Date().toLocaleTimeString();
      })
      .catch(function () {
        if (status) status.textContent = "连接中断，正在重试…";
      });
  }

  setInterval(tick, 5000);
})();
