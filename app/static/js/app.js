(function(){
  // --- type-ahead search (ARIA combobox), "/" focuses it, "?" opens Help
  var gs=document.getElementById('gsearch'),gl=document.getElementById('gsuggest');
  if(gs&&gl){var timer=null,items=[],cur=-1,seq=0;
    var close=function(){gl.hidden=true;gs.setAttribute('aria-expanded','false');cur=-1;gs.removeAttribute('aria-activedescendant');};
    var mark=function(i){var lis=gl.querySelectorAll('li');lis.forEach(function(l,j){l.setAttribute('aria-selected',j===i?'true':'false');});cur=i;if(lis[i]){gs.setAttribute('aria-activedescendant',lis[i].id);lis[i].scrollIntoView({block:'nearest'});}};
    var render=function(res){items=res;gl.innerHTML='';if(!res.length){close();return;}
      res.forEach(function(r,i){var li=document.createElement('li');li.id='gs'+i;li.setAttribute('role','option');li.setAttribute('aria-selected','false');
        var k=document.createElement('span');k.className='kind';k.textContent=r.kind;li.appendChild(k);li.appendChild(document.createTextNode(r.label));
        if(r.detail){var sm=document.createElement('small');sm.textContent=r.detail;li.appendChild(sm);}
        li.addEventListener('mousedown',function(e){e.preventDefault();window.location=r.url;});gl.appendChild(li);});
      gl.hidden=false;gs.setAttribute('aria-expanded','true');};
    gs.addEventListener('input',function(){clearTimeout(timer);var q=gs.value.trim();if(q.length<2){close();return;}
      timer=setTimeout(function(){var my=++seq;fetch('/search/suggest?q='+encodeURIComponent(q),{credentials:'same-origin',headers:{'Accept':'application/json'}})
        .then(function(r){return r.ok?r.json():{results:[]};}).then(function(j){if(my===seq)render(j.results||[]);}).catch(close);},180);});
    gs.addEventListener('keydown',function(e){if(gl.hidden)return;
      if(e.key==='ArrowDown'){e.preventDefault();mark(Math.min(items.length-1,cur+1));}
      else if(e.key==='ArrowUp'){e.preventDefault();mark(Math.max(0,cur-1));}
      else if(e.key==='Enter'&&cur>=0){e.preventDefault();window.location=items[cur].url;}
      else if(e.key==='Escape'){close();}});
    gs.addEventListener('blur',function(){setTimeout(close,120);});
    document.addEventListener('keydown',function(e){var t=e.target,tag=(t.tagName||'').toLowerCase();
      if(e.ctrlKey||e.metaKey||e.altKey||tag==='input'||tag==='textarea'||tag==='select'||t.isContentEditable)return;
      if(e.key==='/'){e.preventDefault();gs.focus();gs.select();}
      else if(e.key==='?'){window.location='/help';}});
  }

  // every column header gets scope=col so screen readers announce headers (rows can opt in with scope=row)
  document.querySelectorAll('thead th:not([scope])').forEach(function(th){th.setAttribute('scope','col');});

  var side=document.getElementById('side');
  // the menu button: on a computer it hides / shows the left menu (remembered per browser); on a phone or tablet (<=860px) it slides the menu in over the page
  var st=document.getElementById('sideToggle'),narrow=window.matchMedia?window.matchMedia('(max-width:860px)'):{matches:false};
  var bd=null;
  var setOpen=function(o){if(!side)return;side.classList.toggle('open',o);document.body.classList.toggle('menu-open',o);
    if(st){st.setAttribute('aria-expanded',o?'true':'false');st.setAttribute('aria-label',o?'Close the menu':'Open the menu');}};
  if(st&&side){
    var sync=function(){if(narrow.matches){var o=side.classList.contains('open');st.setAttribute('aria-expanded',o?'true':'false');st.setAttribute('aria-label',o?'Close the menu':'Open the menu');return;}
      var h=document.body.classList.contains('side-hidden');st.setAttribute('aria-expanded',h?'false':'true');st.setAttribute('aria-label',h?'Show the menu':'Hide the menu');};
    bd=document.createElement('div');bd.className='side-backdrop';bd.setAttribute('aria-hidden','true');document.body.appendChild(bd);
    sync();
    st.addEventListener('click',function(){
      if(narrow.matches){setOpen(!side.classList.contains('open'));return;}
      var h=document.body.classList.toggle('side-hidden');try{localStorage.setItem('evli.side',h?'hidden':'shown');}catch(e){}sync();});
    bd.addEventListener('click',function(){setOpen(false);});
    side.addEventListener('click',function(e){if(narrow.matches&&e.target.closest&&e.target.closest('a'))setOpen(false);});
    document.addEventListener('keydown',function(e){if(e.key==='Escape'&&side.classList.contains('open')){setOpen(false);st.focus();}});
    var onChange=function(){setOpen(false);sync();};
    if(narrow.addEventListener)narrow.addEventListener('change',onChange);else if(narrow.addListener)narrow.addListener(onChange);
  }
  // account menu: close on outside click or Escape
  var um=document.querySelector('details.usermenu');
  if(um){document.addEventListener('click',function(e){if(um.open&&!um.contains(e.target))um.open=false;});
    document.addEventListener('keydown',function(e){if(e.key==='Escape'&&um.open){um.open=false;var s=um.querySelector('summary');if(s)s.focus();}});}
  // confirmation dialogs for destructive actions
  var dlg=document.getElementById('confirmDlg');
  document.addEventListener('submit',function(e){
    var f=e.target;var msg=(e.submitter&&e.submitter.getAttribute('data-confirm'))||f.getAttribute('data-confirm');
    if(!msg||f.dataset.ok==='1')return;
    e.preventDefault();
    if(!dlg||!dlg.showModal){if(window.confirm(msg)){f.dataset.ok='1';f.requestSubmit?f.requestSubmit(e.submitter):f.submit();}return;}
    dlg.querySelector('[data-msg]').textContent=msg;
    dlg.returnValue='';dlg.showModal();
    dlg.addEventListener('close',function h(){dlg.removeEventListener('close',h);
      if(dlg.returnValue==='yes'){f.dataset.ok='1';f.requestSubmit?f.requestSubmit(e.submitter):f.submit();}});
  });
  // select-all checkboxes
  document.querySelectorAll('[data-select-all]').forEach(function(box){
    box.addEventListener('change',function(){document.querySelectorAll(box.getAttribute('data-select-all')).forEach(function(c){c.checked=box.checked;});});
  });
  // flash messages auto-dismiss (ok only)
  setTimeout(function(){document.querySelectorAll('.flash.ok').forEach(function(n){n.style.display='none';});},7000);
  // toast helper
  window.toast=function(msg,err){var t=document.createElement('div');t.className='toast'+(err?' err':'');t.textContent=msg;document.body.appendChild(t);setTimeout(function(){t.remove();},3500);};
  // camera scanning (needs HTTPS or localhost and a browser with BarcodeDetector, e.g. Chrome on Android)
  window.startScanner=function(videoEl,onCode,statusEl){
    var say=function(m){if(statusEl)statusEl.textContent=m;};
    var tip=' Recommended: use your phone\u2019s built-in Camera app to scan the tag (it opens the asset), or type / scan the code into the box.';
    if(!window.isSecureContext){say('Live camera scanning needs a secure (https) connection, and this page was opened over plain http. Open the system with its https address (ask your administrator, or install the EVLI certificate from /phone-setup).'+tip);return null;}
    if(!(navigator.mediaDevices&&navigator.mediaDevices.getUserMedia)){say('This browser cannot use the camera.'+tip);return null;}
    if(!('BarcodeDetector' in window)){say('This browser (for example Safari on iPhone, or Firefox) has no built-in QR reader. Chrome on Android has one.'+tip);return null;}
    var det;try{det=new BarcodeDetector({formats:['qr_code']});}catch(e){say('QR reading is not supported on this device.'+tip);return null;}
    var stream=null,stop=false,last='',lastT=0,timer=null;
    var halt=function(){stop=true;clearTimeout(timer);if(stream)stream.getTracks().forEach(function(t){t.stop();});stream=null;videoEl.style.display='none';};
    var open=function(c){return navigator.mediaDevices.getUserMedia(c);};
    // ask for the rear camera, but accept any camera if the device has no rear one
    open({video:{facingMode:{ideal:'environment'}},audio:false}).catch(function(e){
      if(e&&(e.name==='OverconstrainedError'||e.name==='NotFoundError'))return open({video:true,audio:false});throw e;
    }).then(function(s){
      if(stop){s.getTracks().forEach(function(t){t.stop();});return;}
      stream=s;videoEl.srcObject=s;videoEl.setAttribute('playsinline','');videoEl.muted=true;videoEl.style.display='block';
      var pl=videoEl.play();if(pl&&pl.catch)pl.catch(function(){});
      say('Point the camera at the QR code.');
      (function tick(){if(stop)return;
        if(videoEl.readyState<2){timer=setTimeout(tick,200);return;}
        det.detect(videoEl).then(function(c){
          if(c.length){var v=c[0].rawValue;var n=Date.now();if(v&&(v!==last||n-lastT>3000)){last=v;lastT=n;onCode(v);}}
          timer=setTimeout(tick,350);}).catch(function(){timer=setTimeout(tick,600);});})();
    }).catch(function(e){
      var n=e&&e.name;
      if(n==='NotAllowedError'||n==='SecurityError')say('Camera permission was denied. Allow the camera for this site in the browser settings, then reload the page.'+tip);
      else if(n==='NotFoundError')say('No camera was found on this device.'+tip);
      else if(n==='NotReadableError')say('The camera is in use by another app. Close it and try again.'+tip);
      else say('The camera could not be started.'+tip);
    });
    document.addEventListener('visibilitychange',function(){if(document.hidden)halt();});
    return halt;
  };
  // property coverage test (Settings > Property coverage test): is the system, and the address printed in the tags, reachable from this spot?
  var nc=document.getElementById('netcheck');
  if(nc){
    var $=function(i){return document.getElementById(i);},rows=[],qr=nc.getAttribute('data-qr')||'';
    $('nc-origin').textContent=location.origin;
    $('nc-cam').textContent=(window.isSecureContext&&('BarcodeDetector' in window)&&navigator.mediaDevices)?'Live scanner available':'Use the phone Camera app to scan tags (live scanner needs https and Chrome on Android)';
    var timed=function(url,opts,ms){var t0=performance.now(),ac=('AbortController' in window)?new AbortController():null,tm=setTimeout(function(){if(ac)ac.abort();},ms);
      opts=opts||{};opts.cache='no-store';if(ac)opts.signal=ac.signal;
      return fetch(url,opts).then(function(r){clearTimeout(tm);return {ok:(opts.mode==='no-cors')||r.ok,ms:Math.round(performance.now()-t0)};}).catch(function(){clearTimeout(tm);return {ok:false,ms:0};});};
    var cell=function(tr,txt,cls){var td=document.createElement('td');var b=document.createElement('span');b.className='badge '+cls;b.textContent=txt;td.appendChild(b);tr.appendChild(td);};
    var render=function(){var tb=$('nc-rows');tb.innerHTML='';rows.forEach(function(r){var tr=document.createElement('tr');var td=document.createElement('td');td.textContent=r.label;tr.appendChild(td);
      cell(tr,r.sys?'Yes':'No',r.sys?'b-ok':'b-bad');
      cell(tr,r.sys?(r.ms<200?'Good ('+r.ms+' ms)':r.ms<700?'Fair ('+r.ms+' ms)':'Slow ('+r.ms+' ms)'):'-',r.sys?(r.ms<200?'b-ok':r.ms<700?'b-warn':'b-bad'):'b-bad');
      cell(tr,r.tag===null?'Not tested':(r.tag?'Yes':'No'),r.tag===null?'':(r.tag?'b-ok':'b-bad'));tb.appendChild(tr);});};
    $('nc-run').addEventListener('click',function(){
      var label=($('nc-label').value||'').trim()||('Spot '+(rows.length+1)),now=$('nc-now');now.textContent='Testing...';
      timed('/healthz',{credentials:'same-origin'},6000).then(function(a){
        var sameOrigin=qr&&qr.indexOf(location.origin)===0,mixed=location.protocol==='https:'&&qr.indexOf('http:')===0;
        var next=function(tag){rows.push({label:label,sys:a.ok,ms:a.ms,tag:tag});render();
          now.textContent=!a.ok?'No connection from here: weak Wi-Fi, wrong network (guest / mobile data) or the server is off.':(tag===false?'The system answers, but the address printed in the tags does not open from here. If it is a name, ask IT to add it to the router DNS or switch Settings to "Server IP address".':'Tags scanned here will open the system.');};
        if(!a.ok||!qr)return next(a.ok?null:false);
        if(sameOrigin)return next(true);
        if(mixed)return next(null);
        timed(qr.replace(/\/$/,'')+'/healthz',{mode:'no-cors'},6000).then(function(t){next(t.ok);});
      });});
    $('nc-copy').addEventListener('click',function(){var txt=rows.map(function(r){return r.label+'\t'+(r.sys?'reachable '+r.ms+' ms':'NO CONNECTION')+'\t'+(r.tag===null?'tag not tested':(r.tag?'tag opens':'TAG DOES NOT OPEN'));}).join('\n');
      if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(txt).then(function(){window.toast('Results copied');},function(){window.toast('Could not copy',true);});}else{window.toast('Copy is not available on this connection',true);}});
  }
})();

// CSP: no inline handlers. Print / back / "start from" selects are wired here.
document.addEventListener('click',function(e){var t=e.target.closest&&e.target.closest('[data-print],[data-back]');if(!t)return;e.preventDefault();if(t.hasAttribute('data-print'))window.print();else history.back();});
document.addEventListener('change',function(e){var t=e.target;if(t&&t.getAttribute&&t.getAttribute('data-copy-url')&&t.value)location.href=t.getAttribute('data-copy-url')+'?copy='+encodeURIComponent(t.value);});

// Session timeout warning + automatic sign-out. The countdown runs locally; the server is asked before signing out (activity in another tab counts).
(function(){var m=document.querySelector('meta[name="evli-session"]');if(!m||!document.body)return;var idle=parseInt(m.content,10)||3600,left=idle,WARN=120,box=null,tok=function(){var c=document.querySelector('meta[name="csrf-token"]');return c?c.content:'';};
function show(){if(!box){box=document.createElement('div');box.id='session-warning';box.setAttribute('role','alertdialog');box.setAttribute('aria-live','assertive');box.className='flash warn session-warning';box.innerHTML='<span id="sw-text"></span> <button type="button" class="btn sm" id="sw-stay">Stay signed in</button>';document.body.insertBefore(box,document.body.firstChild);document.getElementById('sw-stay').addEventListener('click',stay);}box.hidden=false;var t=document.getElementById('sw-text');t.textContent='You will be signed out in '+Math.floor(left/60)+':'+('0'+(left%60)).slice(-2)+' because of inactivity.';}
function hide(){if(box)box.hidden=true;}
function stay(){fetch('/api/session',{method:'POST',credentials:'same-origin',headers:{'X-CSRF-Token':tok()}}).then(function(r){return r.ok?r.json():null;}).then(function(j){if(j){left=j.remaining;hide();}});}
function check(){fetch('/api/session',{credentials:'same-origin'}).then(function(r){if(!r.ok)throw 0;return r.json();}).then(function(j){if(j.remaining>5){left=j.remaining;if(left>WARN)hide();}else{location.href='/login?expired=idle';}}).catch(function(){location.href='/login?expired=idle';});}
setInterval(function(){left--;if(left<=0){check();left=15;}else if(left<=WARN){show();}},1000);
document.addEventListener('visibilitychange',function(){if(!document.hidden)check();});})();
