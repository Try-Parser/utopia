/* Recognition never executes commands; the form handles completed transcripts. */
(function(root,factory){const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;else root.VoiceInput=api;})(typeof window==='object'?window:globalThis,()=>{
  'use strict';
  const SILENCE_MS=5000;
  function create({Recognition,language,onText,onState,onComplete=()=>{},setTimer=setTimeout,clearTimer=clearTimeout}){
    let current=null;
    const supported=typeof Recognition==='function';
    function clearTimers(session){for(const key of ['quiet','restart']){if(session[key]!==null)clearTimer(session[key]);session[key]=null;}}
    function end(session,message,send=false){
      if(current!==session)return;
      current=null;clearTimers(session);
      const capture=session.capture;session.capture=null;
      if(capture){try{capture.abort();}catch(_){/* Already ended. */}}
      onState(false,message);
      if(send&&session.valid&&session.hasFinal&&!session.interim)onComplete();
    }
    function cancel(){if(current)end(current,'Microphone off.');else onState(false,'Microphone off.');}
    function finish(session){
      if(current!==session||session.finishing)return;
      session.finishing=true;clearTimers(session);
      if(!session.capture){end(session,'Microphone off.',true);return;}
      onState(true,'Finishing the transcript...');
      session.quiet=setTimer(()=>end(session,'Voice input did not finish. Your draft was kept; send it when ready.'),3000);
      try{session.capture.stop();}catch(_){end(session,'Voice input stopped. Your draft was kept; send it when ready.');}
    }
    function waitForSilence(session){
      if(current!==session||session.finishing)return;
      if(session.quiet!==null)clearTimer(session.quiet);
      session.quiet=setTimer(()=>finish(session),SILENCE_MS);
    }
    function begin(session){
      if(current!==session||session.finishing)return;
      let capture;
      try{capture=new Recognition();}catch(_){end(session,'Voice input could not start. You can still type.');return;}
      session.capture=capture;session.speaking=false;
      capture.lang=language||'en-US';capture.continuous=true;capture.interimResults=true;
      const accepted=new Set(),active=()=>current===session&&session.capture===capture;
      capture.onspeechstart=()=>{
        if(!active()||session.finishing)return;
        session.speaking=true;session.restarts=0;
        if(session.quiet!==null)clearTimer(session.quiet);session.quiet=null;
        onState(true,'Listening. Take your time; sends after 5 seconds of silence.');
      };
      capture.onspeechend=()=>{if(!active())return;session.speaking=false;if(session.hasFinal||session.interim)waitForSilence(session);};
      capture.onresult=event=>{
        if(!active())return;
        const interim=[];session.restarts=0;
        for(let i=0;i<event.results.length;i++){
          const result=event.results[i],text=result[0]?.transcript||'';
          if(result.isFinal){if(!accepted.has(i)&&text.trim()){accepted.add(i);session.hasFinal=true;if(onText(text)===false)session.valid=false;}}
          else if(text.trim())interim.push(text);
        }
        session.interim=interim.length>0;
        if(!session.speaking&&(session.hasFinal||session.interim))waitForSilence(session);
        if(!session.finishing)onState(true,interim.length?`Hearing: ${interim.join(' ').slice(0,300)}`:'Listening. Sends after 5 seconds of silence, or choose Finish & send.');
      };
      capture.onerror=event=>{
        if(!active())return;
        const message=['not-allowed','service-not-allowed'].includes(event.error)?'Microphone access was denied. Allow it in your browser, or type your command.':event.error==='no-speech'?'No speech detected. Try again or type your command.':'Voice input stopped. Try again or type your command.';
        end(session,message);
      };
      capture.onend=()=>{
        if(!active())return;session.capture=null;session.speaking=false;
        if(session.finishing){end(session,session.interim?'Some speech was not finalized. Your draft was kept; send it when ready.':'Microphone off.',!session.interim);return;}
        if(session.interim){end(session,'Some speech was not finalized. Your draft was kept; send it when ready.');return;}
        // An engine ending at its own short pause is not the user's send.
        if(session.quiet===null&&(session.hasFinal||session.interim))waitForSilence(session);
        if(++session.restarts>3){end(session,'Voice connection ended repeatedly. Your draft was kept; send it when ready.');return;}
        session.restart=setTimer(()=>{session.restart=null;begin(session);},150);
      };
      try{capture.start();}catch(_){if(active())end(session,'Voice input could not start. You can still type.');}
    }
    function start(){
      if(!supported||current)return;
      const session={capture:null,quiet:null,restart:null,hasFinal:false,interim:false,valid:true,finishing:false,speaking:false,restarts:0};
      current=session;onState(true,'Listening. Take your time; sends after 5 seconds of silence.');begin(session);
    }
    function stop(){if(current)finish(current);}
    return {supported,start,stop,cancel};
  }
  return {create,SILENCE_MS};
});
