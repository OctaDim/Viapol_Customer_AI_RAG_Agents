const $=id=>document.getElementById(id);
const runtime=await (await fetch('/runtime.json')).json();
function operationId(){return Array.from(crypto.getRandomValues(new Uint8Array(16)), n=>n.toString(16).padStart(2,'0')).join('')}
let lang=localStorage.getItem('lang')||'ru', token=localStorage.getItem('session'), busy=false, last=0;
const words=(ru,en)=>lang==='en'?en:ru;
function language(){
 document.documentElement.lang=lang;$('lang').value=lang;
 for(const [id,ru,en] of [['title','Куда поедем?','Where would you like to go?'],['intro','Подберём экскурсию или тур по Беларуси.','Find a tour or an excursion in Belarus.'],['manual','По параметрам','Choose dates and group'],['call','Связаться с сотрудником','Contact staff'],['send','Отправить','Send'],['search','Найти','Find trips']])$(id).textContent=words(ru,en);
 $('size').placeholder=words('Участники','Group size');$('text').placeholder=words('Что вы хотели бы увидеть?','What would you like to see?');
}
async function api(path,data){
 const r=await fetch(runtime.api+path,{method:data?'POST':'GET',headers:{...(token?{Authorization:'Bearer '+token}:{}),...(data?{'Content-Type':'application/json'}:{})},body:data?JSON.stringify(data):undefined});
 if(!r.ok)throw Error('HTTP '+r.status);return r.json()
}
function tag(name,text){let e=document.createElement(name);e.textContent=text;return e}
function paint(h){
 for(const m of h.messages){if(m.id<=last)continue;let a=tag('article','');a.className=m.author;
 a.append(tag('small',({ai:words('Помощник','Assistant'),staff:words('Сотрудник Виаполя','Viapol staff'),tourist:words('Вы','You'),system:'Виаполь'})[m.author]||m.author),document.createTextNode(m.body));
 $('history').append(a);last=m.id}
 $('options').replaceChildren();
 for(const c of h.options){let a=tag('article','');if(c.photo){let img=new Image();img.alt='';img.loading='lazy';img.src=c.photo;img.onerror=()=>img.remove();a.append(img)}
 a.append(tag('h2',c.title),tag('p',c.route),tag('p',c.date+' · '+c.price));let b=tag('button',words('Хочу поехать','I want to go'));b.onclick=()=>send('pick:'+c.key);a.append(b);$('options').append(a)}
}
async function sync(){paint(await api('/v1/history?after='+last))}
function status(t){$('status').textContent=t}
async function send(text){
 if(busy||!text.trim())return;
 if(!navigator.onLine){status(words('Нет связи. Сообщение сохранено как черновик.','Offline. Your draft has been saved.'));return}
 busy=true;$('send').disabled=true;
 const prior=JSON.parse(localStorage.getItem('pending')||'null');
 const operation=prior?.text===text?prior.operation:operationId();localStorage.setItem('pending',JSON.stringify({text,operation}));
 try{await api('/v1/messages',{text,lang,operation});localStorage.removeItem('pending');localStorage.removeItem('draft');$('text').value='';await sync();status('')}
 catch{status(words('Не удалось подтвердить отправку. Повторите отправку.','Delivery unconfirmed. Please retry.'))}
 finally{busy=false;$('send').disabled=false}
}
language();$('lang').onchange=()=>{lang=$('lang').value;localStorage.setItem('lang',lang);language()};
$('text').value=localStorage.getItem('draft')||'';$('text').oninput=()=>localStorage.setItem('draft',$('text').value);
$('compose').onsubmit=e=>{e.preventDefault();send($('text').value)};$('manual').onclick=()=>{$('params').hidden=!$('params').hidden};
$('params').onsubmit=e=>{e.preventDefault();send($('day').value+' '+$('size').value+words(' человек',' people'))};
$('call').onclick=()=>send(words('Позовите сотрудника','Contact staff'));
async function listen(){
 try{if(!token){token=(await api('/v1/sessions',{lang})).token;localStorage.setItem('session',token)}
 await sync();const r=await fetch(runtime.api+'/v1/events?after='+last,{headers:{Authorization:'Bearer '+token}});if(r.ok && (await r.text()).includes('data:'))await sync()}
 catch{status(words('Нет связи с помощником','Assistant is offline'))}
 setTimeout(listen,2000)
}
listen();
if(runtime.role==='pwa'&&'serviceWorker' in navigator)navigator.serviceWorker.register('/sw.js');
