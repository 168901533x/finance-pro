/* 登录 / 注册双 Tab；成功后按角色分流 */
(function () {
  'use strict';

  var KB = window.FinanceKB;
  var Auth = KB.Auth;

  var tabLogin = document.getElementById('tabLogin');
  var tabRegister = document.getElementById('tabRegister');
  var loginForm = document.getElementById('loginForm');
  var registerForm = document.getElementById('registerForm');
  var messageBox = document.getElementById('authMessage');
  var authPanel = document.getElementById('authPanel');
  var entryPanel = document.getElementById('entryPanel');

  function showMessage(text, isError) {
    messageBox.textContent = text;
    messageBox.classList.toggle('error', !!isError);
    messageBox.classList.toggle('ok', !isError);
    messageBox.hidden = false;
  }

  function switchTab(mode) {
    var isLogin = mode === 'login';
    tabLogin.classList.toggle('active', isLogin);
    tabRegister.classList.toggle('active', !isLogin);
    loginForm.hidden = !isLogin;
    registerForm.hidden = isLogin;
    messageBox.hidden = true;
  }

  tabLogin.addEventListener('click', function () { switchTab('login'); });
  tabRegister.addEventListener('click', function () { switchTab('register'); });

  function route(data) {
    Auth.save(data);
    if (data.role === 'admin') {
      // 管理员：展示入口选择
      authPanel.hidden = true;
      entryPanel.hidden = false;
      document.getElementById('enterChat').addEventListener('click', function () { location.replace('chat.html'); });
      document.getElementById('enterImport').addEventListener('click', function () { location.replace('import.html'); });
    } else {
      location.replace('chat.html');
    }
  }

  async function submit(url, username, password, button, fallback) {
    button.disabled = true;
    messageBox.hidden = true;
    try {
      var res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: username, password: password })
      });
      if (!res.ok) {
        showMessage(await KB.readError(res, fallback), true);
        return;
      }
      route(await res.json());
    } catch (err) {
      showMessage('网络异常，无法连接服务', true);
    } finally {
      button.disabled = false;
    }
  }

  loginForm.addEventListener('submit', function (event) {
    event.preventDefault();
    submit(
      '/api/auth/login',
      document.getElementById('loginUsername').value,
      document.getElementById('loginPassword').value,
      document.getElementById('loginSubmit'),
      '用户名或密码错误'
    );
  });

  registerForm.addEventListener('submit', function (event) {
    event.preventDefault();
    submit(
      '/api/auth/register',
      document.getElementById('registerUsername').value,
      document.getElementById('registerPassword').value,
      document.getElementById('registerSubmit'),
      '注册失败'
    );
  });

  // 直接打开本地文件时无法调用后端接口：提示并禁用提交
  if (location.protocol === 'file:') {
    showMessage(KB.FILE_HINT, true);
    document.getElementById('loginSubmit').disabled = true;
    document.getElementById('registerSubmit').disabled = true;
    return;
  }

  // 已登录时直接进入对应页面
  if (Auth.token()) {
    Auth.guard().then(function (me) {
      if (me) { location.replace(me.role === 'admin' ? 'import.html' : 'chat.html'); }
    });
  }
})();
