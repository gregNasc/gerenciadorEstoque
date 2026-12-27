(() => {
  const aviso = document.getElementById('monitor-atualizacao');
  const painel = aviso?.closest('.monitor-shell');
  if (!painel) return;
  const atualizar = async () => {
    if (document.hidden || painel.contains(document.activeElement) || !window.getSelection().isCollapsed) return;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(location.href, {cache:'no-store', redirect:'error', signal:controller.signal});
      if (!response.ok) throw Error();
      const html = new DOMParser().parseFromString(await response.text(), 'text/html');
      const novo = html.getElementById('monitor-atualizacao')?.closest('.monitor-shell');
      if (!novo) throw Error();
      novo.querySelectorAll('script').forEach(s => s.remove());
      novo.querySelector('#monitor-atualizacao').remove();
      painel.replaceChildren(...novo.childNodes, aviso);
      aviso.textContent = 'Página consultada às ' + new Date().toLocaleTimeString('pt-BR');
    } catch {
      aviso.textContent = 'Não foi possível atualizar. Confira a sessão e a conexão.';
    } finally { clearTimeout(timer); }
  };
  aviso.textContent = 'Atualização automática a cada 30 segundos';
  setInterval(atualizar, 30000);
})();
