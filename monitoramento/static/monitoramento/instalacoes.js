(() => {
  const form=document.querySelector('#ti'), btn=document.querySelector('#aprovar');
  if (!btn) return;
  const aviso=document.querySelector('#aviso'), senha=document.querySelector('#senha');
  if (!window.crypto?.subtle) {aviso.textContent='Use um navegador atualizado em HTTPS.';return;}
  btn.disabled=false;
  form.addEventListener('submit',async ev=>{
    ev.preventDefault();
    const marcados=[...form.querySelectorAll('[data-key]:checked')];
    if (!marcados.length || marcados.length>100) {aviso.textContent='Selecione de 1 a 100 notebooks.';return;}
    const itens={}, raw=new TextEncoder().encode(JSON.stringify({usuario:document.querySelector('#usuario').value.trim(),senha:senha.value}));
    senha.value='';btn.disabled=true;
    try {
      if(raw.length>318) throw Error('Credencial longa demais.');
      for (const el of marcados) {
        const pub=Uint8Array.from(atob(el.dataset.key),c=>c.charCodeAt(0));
        const key=await crypto.subtle.importKey('spki',pub,{name:'RSA-OAEP',hash:'SHA-256'},false,['encrypt']);
        if(key.algorithm.modulusLength!==3072) throw Error('Chave incompatível.');
        const bytes=await crypto.subtle.encrypt({name:'RSA-OAEP'},key,raw);
        itens[el.value]=btoa(String.fromCharCode(...new Uint8Array(bytes)));
      }
      const r=await fetch(location.pathname,{method:'POST',redirect:'error',headers:{'Content-Type':'application/json','X-CSRFToken':form.elements.csrfmiddlewaretoken.value},body:JSON.stringify({empresa:Number(document.querySelector('#empresa').value),itens})});
      const j=await r.json();
      if (!r.ok) throw Error(j.erro);
      marcados.forEach(el=>el.closest('tr').remove());
      aviso.textContent=j.autorizados+' autorizado(s). Aguarde a confirmação no notebook.';
    } catch (err) {aviso.textContent=err.message || 'Não foi possível autorizar. Atualize a lista.';}
    finally {raw.fill(0);btn.disabled=false;}
  });
})();
