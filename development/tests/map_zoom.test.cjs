// Run with: node --test development/tests/map_zoom.test.cjs
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const template = fs.readFileSync(path.join(__dirname, "../../app/frontend/templates/explorer.html"), "utf8");
const handlers = template.slice(template.indexOf("function cancelZoomAnimation(){"),
  template.indexOf('cv.addEventListener("contextmenu"'));

function fixture(reduced = false){
  const events = () => ({
    listeners: {}, style: {},
    addEventListener(name, fn){ (this.listeners[name] ||= []).push(fn); },
    emit(name, event){ for (const fn of this.listeners[name] || []) fn(event); }
  });
  const cv = events(), window = events(), tip = {style:{}}, view = {k:1, ox:20, oy:30};
  cv.clientHeight = 600;
  cv.getBoundingClientRect = () => ({left:10, top:15});
  window.matchMedia = () => ({matches:reduced});
  const frames = new Map(), played = [];
  let next = 0, draws = 0, fits = 0;
  const context = vm.createContext({
    cv, window, view, ZOOM_MIN:0.05, ZOOM_MAX:30,
    drag:null, zoomFrame:0, zoomTarget:1, zoomAnchor:null, zoomTime:null,
    suppressDoubleClick:false, S:{hover:-1}, $:()=>tip,
    draw:()=>draws++, hit:()=>0, play:(...args)=>played.push(args), fitFullMap:()=>fits++,
    requestAnimationFrame:fn=>{frames.set(++next,fn); return next;},
    cancelAnimationFrame:id=>frames.delete(id)
  });
  vm.runInContext(handlers, context);
  const event = (props={}) => ({
    clientX:110, clientY:115, offsetX:100, offsetY:100, button:0, altKey:false,
    detail:1, preventDefault(){this.prevented=true;}, ...props
  });
  const frame = time => {
    const pending = [...frames.values()];
    frames.clear();
    for (const fn of pending) fn(time);
  };
  return {cv, window, view, frames, played, event, frame, context,
    draws:()=>draws, fits:()=>fits};
}

function near(a,b){ assert.ok(Math.abs(a-b)<1e-8, `${a} != ${b}`); }

test("wheel animates toward the cursor and accumulates input", ()=>{
  const f=fixture(), anchorWorld=(100-f.view.ox)/f.view.k;
  f.cv.emit("wheel",f.event({deltaY:-100,deltaMode:0}));
  assert.equal(f.view.k,1);
  f.frame(16);
  assert.ok(f.view.k>1 && f.view.k<Math.exp(0.14));
  f.cv.emit("wheel",f.event({deltaY:-100,deltaMode:0}));
  for(let t=32;t<1500;t+=16) f.frame(t);
  near(f.view.k,Math.exp(0.28));
  near((100-f.view.ox)/f.view.k,anchorWorld);
  assert.equal(f.frames.size,0);
});

test("Alt drag zooms vertically without playing or fitting", ()=>{
  const f=fixture(), down=f.event({altKey:true});
  f.cv.emit("mousedown",down);
  assert.equal(down.prevented,true);
  f.window.emit("mousemove",f.event({clientY: -5}));
  near(f.view.k,2);
  near((100-f.view.ox)/f.view.k,80);
  f.window.emit("mousemove",f.event({clientY:235}));
  near(f.view.k,0.5);
  f.window.emit("mouseup",f.event({target:f.cv}));
  f.cv.emit("dblclick",f.event());
  assert.equal(f.played.length,0);
  assert.equal(f.fits(),0);
});

test("pan cancels wheel animation and only left clicks play", ()=>{
  const f=fixture();
  f.cv.emit("wheel",f.event({deltaY:-100,deltaMode:0}));
  f.frame(16);
  f.cv.emit("mousedown",f.event({button:1}));
  assert.equal(f.frames.size,0);
  const ox=f.view.ox, oy=f.view.oy;
  f.window.emit("mousemove",f.event({clientX:140,clientY:105}));
  near(f.view.ox,ox+30); near(f.view.oy,oy-10);
  f.window.emit("mouseup",f.event({button:1,target:f.cv}));
  f.cv.emit("mousedown",f.event({button:1}));
  f.window.emit("mouseup",f.event({button:1,target:f.cv}));
  assert.equal(f.played.length,0);
  f.cv.emit("mousedown",f.event());
  f.window.emit("mouseup",f.event({target:f.cv}));
  assert.equal(f.played.length,1);
  f.cv.emit("mousedown",f.event({button:2}));
  f.window.emit("mousemove",f.event({clientX:200}));
  near(f.view.ox,ox+30);
});

test("reduced motion is immediate, limits hold, and blur ends a drag", ()=>{
  const f=fixture(true);
  for(let i=0;i<100;i++) f.cv.emit("wheel",f.event({deltaY:-3,deltaMode:1}));
  assert.equal(f.view.k,30);
  for(let i=0;i<200;i++) f.cv.emit("wheel",f.event({deltaY:3,deltaMode:1}));
  assert.equal(f.view.k,0.05);
  assert.equal(f.frames.size,0);
  f.cv.emit("mousedown",f.event({altKey:true}));
  f.window.emit("blur",{});
  const k=f.view.k;
  f.window.emit("mousemove",f.event({clientY:-100}));
  near(f.view.k,k);
});
