"""MoviePilot V3 插件设置中的独立安全录入弹窗。"""

import json as _json
import re as _re

from .secure_page import FIELDS as _FIELDS

__all__ = ["secure_onclick"]


def secure_onclick(plugin_id: str) -> str:
    """返回 FormRender 所需的完整 JS 函数表达式。"""
    if not _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", plugin_id):
        raise ValueError("无效的插件实例 ID")
    config = _json.dumps((plugin_id, _FIELDS))
    return f"async (event) => {{\n  const [pluginId, fields] = {config};\n" + _BODY


_BODY = r"""  event?.preventDefault?.();
  if (window.location.protocol !== 'https:') {
    window.alert('安全录入仅支持 HTTPS，请改用 HTTPS 打开 MoviePilot。');
    return;
  }
  const api = window.MoviePilotAPI;
  if (typeof api?.get !== 'function' || typeof api?.post !== 'function') {
    window.alert('当前页面未提供 MoviePilot API，请在新版 MoviePilot 插件设置中打开安全录入。');
    return;
  }
  const path = 'plugin/' + encodeURIComponent(pluginId) + '/secure';
  // 宿主默认 Toast 可能显示服务端错误内容，录入只显示本地固定提示。
  const requestOptions = {feedback: 'silent', timeout: 15000};
  const statusCode = error => error?.response?.status ?? error?.status;
  const failure = (code, saving) => {
    if (code === 401) return '登录状态已失效，请重新登录 MoviePilot。';
    if (code === 403) return saving
      ? '无法保存：权限不足或票据已失效，请关闭后以管理员身份重新打开。'
      : '无法打开安全录入，请确认以管理员身份通过 HTTPS 登录，并检查插件的加密配置。';
    if (code === 429) return '请求过于频繁，请稍后重新打开安全录入。';
    return saving ? '无法确认保存结果，请关闭后重新打开核对。' : '无法打开安全录入，请关闭后重试。';
  };
  const id = 'oyunfor-secure-dialog';
  if (document.getElementById(id)) return;

  const make = (tag, text) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const style = (node, values) => Object.assign(node.style, values);
  const dialog = make('dialog');
  dialog.id = id;
  style(dialog, {
    position: 'fixed', inset: '0', margin: 'auto', boxSizing: 'border-box',
    width: 'min(calc(100% - 1.5rem), 34rem)', maxHeight: 'calc(100vh - 1.5rem)',
    maxBlockSize: 'calc(100dvh - 1.5rem)', overflow: 'auto', overscrollBehavior: 'contain',
    colorScheme: 'light dark', color: 'CanvasText', background: 'Canvas',
    padding: '1rem', border: '1px solid GrayText', borderRadius: '12px', overflowWrap: 'anywhere'
  });
  const title = make('h2', 'Oyunfor 安全录入');
  title.id = id + '-title';
  dialog.setAttribute('aria-labelledby', title.id);
  const status = make('p', '正在获取安全录入票据…');
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  let ticket = '';
  const controls = [];
  const scrub = () => {
    ticket = '';
    for (const {control, clear} of controls) {
      if (control) control.value = '';
      if (clear) clear.checked = false;
    }
    controls.length = 0;
  };
  const close = make('button', '关闭');
  close.type = 'button';
  close.autofocus = true;
  style(close, {minHeight: '44px', padding: '0.5rem 1rem', border: '1px solid GrayText', borderRadius: '6px'});
  const dismiss = () => {
    scrub();
    if (dialog.open) dialog.close();
    dialog.remove();
  };
  close.addEventListener('click', dismiss);
  dialog.addEventListener('close', dismiss, {once: true});
  dialog.addEventListener('cancel', event => { event.preventDefault(); dismiss(); });
  // 避免底层 Vuetify 设置弹层在 document/window 抢焦点或响应 Escape。
  dialog.addEventListener('focusin', event => event.stopPropagation());
  dialog.addEventListener('keydown', event => { if (event.key === 'Escape') event.stopPropagation(); });
  dialog.append(title, status, close);
  document.body.append(dialog);
  try {
    dialog.showModal();
  } catch {
    dismiss();
    window.alert('当前浏览器无法打开安全录入弹窗，请使用支持此功能的新版浏览器。');
    return;
  }

  let reply;
  try {
    reply = await api.get(path, requestOptions);
  } catch (error) {
    if (dialog.open) status.textContent = failure(statusCode(error), false);
    return;
  }
  if (!dialog.open) return;
  if (typeof reply?.ticket !== 'string' || !reply.ticket || !reply.saved ||
      typeof reply.saved !== 'object' || Array.isArray(reply.saved)) {
    status.textContent = failure(undefined, false);
    return;
  }
  ticket = reply.ticket;
  const saved = reply.saved;
  reply = null;
  status.textContent = '';
  const notes = make('p', '只需录入登录信息。留空不变，勾选删除优先。票据可保存一次，10 分钟内有效。付款及 3DS 请在官网完成。');
  const form = make('form');
  form.method = 'dialog';
  form.autocomplete = 'off';
  form.noValidate = true;
  style(form, {marginTop: '0.75rem'});
  const group = make('fieldset');
  style(group, {display: 'grid', gap: '0.75rem', minInlineSize: '0', border: '0', padding: '0'});
  for (const [key, label, kind] of fields) {
    // 旧版卡信息保留在保险箱中，只允许用户主动删除，不再接受录入。
    if (key.startsWith('card_')) {
      if (saved[key]) {
        const removal = make('label');
        const clear = make('input');
        clear.type = 'checkbox';
        removal.append(clear, make('span', ' 删除旧版保存的' + label));
        group.append(removal);
        controls.push({key, control: null, clear});
      }
      continue;
    }
    const row = make('div');
    const caption = make('label', label);
    style(caption, {display: 'block'});
    const control = make(kind === 'textarea' ? 'textarea' : 'input');
    if (kind !== 'textarea') control.type = kind;
    else control.rows = 3;
    control.autocomplete = 'off';
    control.autocapitalize = 'off';
    control.spellcheck = false;
    style(control, {
      display: 'block', boxSizing: 'border-box', width: '100%', padding: '0.5rem',
      fontSize: 'max(1rem, 16px)', border: '1px solid GrayText', borderRadius: '6px'
    });
    caption.append(control);
    row.append(caption);
    let clear;
    const hint = saved[key];
    if (typeof hint === 'string' && hint) {
      row.append(make('small', '已保存：' + hint));
      control.placeholder = '留空不修改';
      clear = make('input');
      clear.type = 'checkbox';
      const removal = make('label');
      style(removal, {display: 'flex', gap: '0.5rem', alignItems: 'center', minHeight: '44px'});
      removal.append(clear, make('span', '删除已保存的' + label));
      row.append(removal);
    }
    controls.push({key, control, clear});
    group.append(row);
  }
  const submit = make('button', '加密保存');
  submit.type = 'submit';
  style(submit, {minHeight: '44px', width: '100%', padding: '0.5rem', marginTop: '0.75rem',
    border: '1px solid GrayText', borderRadius: '6px'});
  const finish = (message) => {
    scrub();
    dialog.append(status);
    close.focus({preventScroll: true});
    form.remove();
    status.textContent = message;
  };
  form.addEventListener('submit', async event => {
    event.preventDefault();
    event.stopPropagation();
    if (!dialog.open || !ticket || submit.disabled) return;
    submit.disabled = group.disabled = true;
    status.textContent = '正在保存…关闭窗口不会撤回已发送的请求。';
    try {
      const data = new FormData();
      data.append('t', ticket);
      for (const {key, control, clear} of controls) {
        if (clear?.checked) data.append('clear_' + key, '1');
        else if (control?.value.trim()) data.append(key, control.value);
      }
      const result = await api.post(path, data, requestOptions);
      if (!dialog.open) return;
      finish(result?.ok === true ? '录入已处理，未修改的项目保持不变。' : failure(undefined, true));
    } catch (error) {
      if (!dialog.open) return;
      const code = statusCode(error);
      if (code === 400) {
        status.textContent = '录入格式有误，请检查登录信息后重试（Cookie 使用 name=value）。';
        submit.disabled = group.disabled = false;
        return;
      }
      finish(failure(code, true));
    }
  });
  form.append(notes, group, status, submit);
  dialog.append(form);
}"""
