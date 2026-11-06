import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createPlaybackFade} from '../src/helper/static/playlist-audio-fade.js';

function fixture({muted=false}={}){
 let time=0,nextId=0;
 const frames=new Map(),timers=new Map();
 const clock={
  performance:{now:()=>time},
  requestAnimationFrame:fn=>{frames.set(++nextId,fn);return nextId;},
  cancelAnimationFrame:id=>frames.delete(id),
  setTimeout:(fn,delay)=>{timers.set(++nextId,{fn,at:time+delay});return nextId;},
  clearTimeout:id=>timers.delete(id),
 };
 const audio={volume:.6,muted,paused:true,pauseCount:0,
  play(){this.paused=false;return Promise.resolve();},
  pause(){this.paused=true;this.pauseCount++;},
 };
 const fade=createPlaybackFade(audio,{view:clock});
 function advance(ms,{paint=true}={}){
  time+=ms;
  if(paint){const callbacks=[...frames.values()];frames.clear();for(const fn of callbacks)fn(time);}
  for(const [id,row] of [...timers])if(row.at<=time){timers.delete(id);row.fn();}
 }
 return {audio,fade,advance,frames,timers};
}

test('play fades from silence to the chosen volume only once playback starts',async()=>{
 const {audio,fade,advance,frames,timers}=fixture();
 const playing=fade.play();
 assert.equal(audio.volume,0);
 assert.equal(fade.volume,.6);
 await playing;
 advance(150);
 assert.ok(audio.volume>0&&audio.volume<.6);
 advance(150);
 assert.equal(audio.volume,.6);
 assert.equal(frames.size+timers.size,0);
});

test('pause fades out before pausing and remembers the user volume',async()=>{
 const {audio,fade,advance,frames,timers}=fixture();
 await fade.play();advance(300);
 fade.pause();
 assert.equal(audio.paused,false);
 assert.equal(fade.pausing,true);
 advance(150);
 assert.ok(audio.volume>0&&audio.volume<.6);
 advance(150);
 assert.equal(audio.volume,0);
 assert.equal(audio.paused,true);
 assert.equal(audio.pauseCount,1);
 assert.equal(fade.volume,.6);
 assert.equal(fade.pausing,false);
 assert.equal(frames.size+timers.size,0);
});

test('quick resume cancels the old pause instead of stopping resumed audio',async()=>{
 const {audio,fade,advance}=fixture();
 await fade.play();advance(300);
 fade.pause();advance(100);
 const partial=audio.volume;
 await fade.play();
 assert.equal(audio.volume,partial);
 advance(1000);
 assert.equal(audio.paused,false);
 assert.equal(audio.pauseCount,0);
 assert.equal(audio.volume,.6);
});

test('volume changes during a fade do not overwrite the stored volume or unmute',async()=>{
 const {audio,fade,advance}=fixture();
 await fade.play();advance(150);
 fade.volume=.2;
 assert.equal(fade.volume,.2);
 assert.ok(audio.volume>0&&audio.volume<.2);
 audio.muted=true;advance(150);
 assert.equal(audio.volume,.2);
 assert.equal(audio.muted,true);
 fade.pause();
 assert.equal(audio.paused,true);
 assert.equal(fade.volume,.2);
});

test('a background tab still completes a pause without animation frames',async()=>{
 const {audio,fade,advance,frames,timers}=fixture();
 await fade.play();advance(300);
 fade.pause();advance(1000,{paint:false});
 assert.equal(audio.paused,true);
 assert.equal(audio.volume,0);
 assert.equal(frames.size+timers.size,0);
});

test('source replacement resets the envelope and cancels every old callback',async()=>{
 const {audio,fade,advance,frames,timers}=fixture();
 await fade.play();advance(300);
 fade.pause();advance(100);
 audio.pause();fade.reset();
 await fade.play();advance(1000);
 assert.equal(audio.paused,false);
 assert.equal(audio.pauseCount,1);
 assert.equal(audio.volume,.6);
 assert.equal(frames.size+timers.size,0);
});

test('a failed play restores volume and remains retryable',async()=>{
 const {audio,fade,advance}=fixture();
 audio.play=()=>Promise.reject(Object.assign(new Error('blocked'),{name:'NotAllowedError'}));
 await assert.rejects(fade.play(),{name:'NotAllowedError'});
 assert.equal(audio.volume,.6);
 assert.equal(fade.volume,.6);
 audio.play=function(){this.paused=false;return Promise.resolve();};
 await fade.play();advance(300);
 assert.equal(audio.volume,.6);
});

test('late play promises cannot fade or stop a newer playback request',async()=>{
 const {audio,fade,advance}=fixture();
 let resolveOld;
 audio.play=function(){this.paused=false;return new Promise(resolve=>{resolveOld=resolve;});};
 const old=fade.play();
 fade.pause();advance(300);
 audio.play=function(){this.paused=false;return Promise.resolve();};
 await fade.play();advance(300);
 resolveOld();await old;advance(1000);
 assert.equal(audio.volume,.6);
 assert.equal(audio.paused,false);
});
