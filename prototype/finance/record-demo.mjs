// Run through ego-browser nodejs. The caller supplies its existing Page.
// Captures only this local prototype. No browser creation or app data access.
import { mkdir, writeFile } from 'node:fs/promises';
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));

export async function recordDemo(page,{mobile=false,chartOnly=false,directory}) {
  if(!directory.startsWith('/'))throw new Error('Use an absolute frame directory');
  await mkdir(directory,{recursive:true});
  await page.goto(new URL('./index.html', import.meta.url).href);
  await page.cdp('Emulation.setDeviceMetricsOverride',{width:mobile?390:1440,height:mobile?844:1080,deviceScaleFactor:1,mobile});
  await page.waitForFunction(()=>document.getAnimations().every(a=>a.playState!=='running'));
  // A recording-only pointer makes actual click locations legible in the GIF.
  await page.evaluate(()=>{
    const pointer=document.createElement('div');pointer.id='recording-pointer';
    Object.assign(pointer.style,{position:'fixed',width:'16px',height:'16px',border:'2px solid #faf4df',borderRadius:'50%',background:'#e9ba7a66',boxShadow:'0 0 0 4px #0003',pointerEvents:'none',zIndex:9999,left:'-30px',top:'-30px'});
    document.body.append(pointer);
    document.addEventListener('pointermove',e=>{pointer.style.left=(e.clientX-8)+'px';pointer.style.top=(e.clientY-8)+'px';});
    document.addEventListener('pointerdown',()=>pointer.animate([{transform:'scale(.65)',boxShadow:'0 0 0 0 #e9ba7a99'},{transform:'scale(1)',boxShadow:'0 0 0 18px #e9ba7a00'}],{duration:350}));
  });
  const frames=[],events=[];
  let finished=false;
  const began=performance.now();
  async function capture() {
    // Bounded recording, not service polling. PNGs retain actual browser pixels.
    while(!finished && performance.now()-began<55000) {
      const time=performance.now()-began;
      const {data}=await page.cdp('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
      const file=`frame-${String(frames.length).padStart(4,'0')}.png`;
      await writeFile(`${directory}/${file}`,Buffer.from(data,'base64'));
      frames.push({file,time});
      await pause(Math.max(0,83-(performance.now()-began-time)));
    }
  }
  async function click(selector,hold=700) {
    events.push({time:performance.now()-began,action:'click',selector});
    await page.click(selector);await pause(hold);
  }
  const capturing=capture();
  try {
    await pause(650);
    if(chartOnly) {
      for(const index of [3,11,23]) {
        if(mobile)await click(`[data-trend-index="${index}"]`,650);
        else{await page.hover(`[data-trend-index="${index}"]`);await pause(650);}
      }
      await click('[data-period="week"]',900);
      await click('[data-trend-index="2"]',900);
      await click('#trend-compare',900);
      await click('[data-trend-index="4"]',900);
      await click('#trend-compare',550);
      await click('[data-period="day"]',750);
      await click('#month-trigger',450);
      await click('#month-options [data-value="9"]',1000);
      await click('#month-trigger',400);
      await click('#month-options [data-value="10"]',1000);
    } else {
    await click('#month-trigger');
    await click('#month-options [data-value="9"]',1000);
    await click('#month-trigger',400);
    await click('#month-options [data-value="10"]',850);
    await click('[data-period="week"]',1000);
    if(!mobile) {await page.hover('[data-trend-index="1"]');await pause(850);}
    await click('.category-list [data-category="餐饮"]',800);
    await click(mobile?'#all-records .record-button:first-child':'#all-records tbody tr:first-child',1100);
    await click('#close-dialog',600);
    await page.fill('#search','出行');await pause(650);
    await click('#clear-filter',800);
    await page.fill('#search','');await pause(600);
    const nav=mobile?'.mobile-nav':'.desktop-nav';
    await click(nav+' [data-navigate="accounts"]',1000);
    await click('#currency-trigger',500);
    await click('#currency-options [data-value="USD"]',850);
    await click(nav+' [data-navigate="analysis"]',1000);
    await click(nav+' [data-navigate="overview"]',900);
    await click('#book-trigger',450);
    await click('#book-options [data-value="travel"]',1000);
    await click('#refresh',1000);
    }
  } finally {
    finished=true;await capturing;
    await page.evaluate(()=>document.querySelector('#recording-pointer')?.remove());
    const manifest=frames.map((f,i)=>`file '${f.file}'\nduration ${((frames[i+1]?.time??(f.time+120))-f.time)/1000}`).join('\n');
    await writeFile(`${directory}/frames.txt`,manifest+`\nfile '${frames.at(-1).file}'\n`);
    await writeFile(`${directory}/capture.json`,JSON.stringify({mobile,frames:frames.length,durationMs:performance.now()-began,events},null,2));
  }
  return {directory,frames:frames.length,durationMs:Math.round(performance.now()-began)};
}
