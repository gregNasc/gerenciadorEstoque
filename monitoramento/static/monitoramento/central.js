(() => {
  const shell = document.querySelector('[data-central-url]');
  const target = document.getElementById('central-live');
  const button = document.getElementById('central-refresh');
  const status = document.getElementById('central-refresh-state');
  if (!shell || !target) return;
  let controller = null, requestNumber = 0, socket = null;
  let version = Number(shell.dataset.centralVersion || 0);
  let reconnectTimer = null, pollTimer = null, staleTimer = null, debounceTimer = null;
  let reconnectAttempt = 0, stopped = false, live = false;
  const setState = (text) => { if (status) status.textContent = text; };
  const stopTimers = () => {
    clearTimeout(reconnectTimer); clearInterval(pollTimer);
    clearTimeout(staleTimer); clearTimeout(debounceTimer);
    reconnectTimer = pollTimer = staleTimer = debounceTimer = null;
  };
  const scheduleStale = () => {
    clearTimeout(staleTimer);
    staleTimer = setTimeout(() => setState('Dados desatualizados · verifique a conexão.'), 90000);
  };
  const refresh = async () => {
    if (document.hidden || stopped) return false;
    controller?.abort(); controller = new AbortController();
    const current = ++requestNumber;
    try {
      button?.setAttribute('disabled', 'disabled'); setState('Atualizando…');
      const response = await fetch(`${shell.dataset.centralUrl}${window.location.search}`, {
        headers: {'X-Requested-With': 'XMLHttpRequest'}, signal: controller.signal, credentials: 'same-origin',
      });
      if (response.status === 401 || response.status === 403) {
        stopped = true; stopTimers(); socket?.close();
        target.innerHTML = '<div class="alert alert-warning">Sua sessão ou permissão mudou. Recarregue a página para continuar.</div>';
        setState('Acesso interrompido.'); return false;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      if (current !== requestNumber) return false;
      const focused = document.activeElement?.id, y = window.scrollY;
      target.innerHTML = payload.html; version = Math.max(version, Number(payload.versao || 0));
      if (focused) document.getElementById(focused)?.focus({preventScroll: true});
      window.scrollTo({top: y, behavior: 'instant'});
      setState(live ? 'Ao vivo · última consulta concluída agora.' : 'Atualização periódica · última consulta concluída agora.');
      scheduleStale(); return true;
    } catch (error) {
      if (error.name !== 'AbortError') setState('Dados desatualizados · nova tentativa automática em andamento.');
      return false;
    } finally { button?.removeAttribute('disabled'); }
  };
  const startPolling = () => {
    live = false;
    if (!pollTimer) pollTimer = setInterval(refresh, 30000);
    setState('Atualização periódica · reconectando ao tempo real.');
  };
  const stopPolling = () => { clearInterval(pollTimer); pollTimer = null; };
  const reconcileDebounced = () => {
    clearTimeout(debounceTimer); debounceTimer = setTimeout(refresh, 250);
  };
  const connect = () => {
    if (stopped || socket || document.hidden) return;
    const protocol = window.location.protocol === 'https:' ? 'wss' : 'ws';
    socket = new WebSocket(`${protocol}://${window.location.host}${shell.dataset.monitoramentoWs}`);
    socket.addEventListener('open', () => {
      live = true; reconnectAttempt = 0; stopPolling(); setState('Ao vivo · reconciliando dados.'); refresh();
    });
    socket.addEventListener('message', (event) => {
      let payload; try { payload = JSON.parse(event.data); } catch (_) { return; }
      if (['assinado', 'pong'].includes(payload.tipo)) {
        if (Number(payload.versao || 0) > version) reconcileDebounced();
      } else if (payload.tipo === 'invalidar' && Number(payload.versao || 0) > version) {
        version = Number(payload.versao); reconcileDebounced();
      }
    });
    socket.addEventListener('close', (event) => {
      socket = null; live = false; startPolling();
      if (event.code === 4403) {
        stopped = true; stopTimers();
        target.innerHTML = '<div class="alert alert-warning">Seu acesso ao monitoramento foi encerrado.</div>';
        setState('Acesso interrompido.'); return;
      }
      const base = Math.min(30000, 1000 * (2 ** reconnectAttempt++));
      reconnectTimer = setTimeout(connect, base + Math.floor(Math.random() * Math.max(250, base * .25)));
    });
    socket.addEventListener('error', () => socket?.close());
  };
  button?.addEventListener('click', refresh);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { refresh(); connect(); } });
  setInterval(() => { if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({tipo: 'ping'})); }, 30000);
  startPolling(); connect(); scheduleStale();
})();
