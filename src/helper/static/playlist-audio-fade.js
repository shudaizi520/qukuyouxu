// A short volume envelope, not a second audio graph or a crossfade between songs.
export function createPlaybackFade(audio,{view=globalThis,duration=300}={}){
 const clamp=value=>Math.max(0,Math.min(1,Number(value)||0));
 let volume=clamp(audio.volume),gain=1,frame=0,timer=0,revision=0,command=0,pausing=false;
 const now=()=>view.performance.now();
 function cancel(){
  revision++;
  if(frame)view.cancelAnimationFrame(frame);
  if(timer)view.clearTimeout(timer);
  frame=timer=0;
 }
 function write(value){gain=value;audio.volume=volume*gain;}
 function ramp(target,done=()=>{}){
  cancel();
  const version=revision,start=now(),from=gain;
  const finish=()=>{
   if(version!==revision)return;
   cancel();write(target);done();
  };
  if(audio.muted||volume===0||from===target){finish();return;}
  function tick(){
   if(version!==revision)return;
   const progress=Math.max(0,Math.min(1,(now()-start)/duration));
   if(progress===1){finish();return;}
   write(from+(target-from)*progress*progress*(3-2*progress));
   frame=view.requestAnimationFrame(tick);
  }
  frame=view.requestAnimationFrame(tick);
  // requestAnimationFrame stops in hidden tabs; a pause must still complete.
  timer=view.setTimeout(finish,duration+80);
 }
 function reset(){command++;cancel();pausing=false;write(1);}
 function play(){
  const requested=++command;
  cancel();pausing=false;
  if(audio.paused)write(0);
  let result;
  try{result=audio.play();}catch(error){reset();throw error;}
  return Promise.resolve(result).then(()=>{
   if(requested===command&&!audio.paused)ramp(1);
  },error=>{
   if(requested===command)reset();
   throw error;
  });
 }
 function pause(){
  command++;pausing=true;
  if(audio.paused){cancel();pausing=false;write(0);audio.pause();return;}
  ramp(0,()=>{pausing=false;audio.pause();});
 }
 return {
  play,pause,reset,
  get pausing(){return pausing;},
  get volume(){return volume;},
  set volume(value){volume=clamp(value);write(gain);},
 };
}
