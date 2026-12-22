(()=>{const base=new URL(document.currentScript.src).origin;
 const button=document.createElement('button');button.textContent='Подобрать поездку';button.setAttribute('aria-expanded','false');
 Object.assign(button.style,{position:'fixed',bottom:'18px',right:'18px',background:'#8c292b',color:'#fff',border:'2px solid white',padding:'14px 24px',borderRadius:'30px',boxShadow:'0 3px 18px #0003',zIndex:10000,font:'bold 16px system-ui',cursor:'pointer'});
 const frame=document.createElement('iframe');frame.title='Помощник Виаполя';frame.src=base+'/chat';frame.hidden=true;
 Object.assign(frame.style,{position:'fixed',bottom:'78px',right:'12px',width:'min(430px,calc(100vw - 24px))',height:'min(650px,calc(100dvh - 96px))',border:'1px solid #a1ad9d',borderRadius:'14px',background:'white',zIndex:10000});
 button.onclick=()=>{frame.hidden=!frame.hidden;button.setAttribute('aria-expanded',String(!frame.hidden));button.textContent=frame.hidden?'Подобрать поездку':'Закрыть'};
 document.body.append(frame,button)})();
