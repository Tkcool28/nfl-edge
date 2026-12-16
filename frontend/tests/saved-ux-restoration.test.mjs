import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import {dirname,resolve} from 'node:path';
import {compareOffer,comparisonLabel,gameComparisonRows} from '../market-compare.js';
const here=dirname(fileURLToPath(import.meta.url));
const root=resolve(here,'..');
const read=name=>readFileSync(resolve(root,name),'utf8');

test('production layout remains primary while seven themes and compare controls are present',()=>{
  const html=read('index.html'),css=read('saved-ux.css');
  for(const marker of ['headlines','games-list','view-detail','view-check','view-bets','view-account','wager-dialog'])assert.match(html,new RegExp(marker));
  for(const marker of ['theme-popover','compare-toggle','compare-info','compare-help'])assert.match(html,new RegExp(marker));
  for(const theme of ['light','cream','slate','mint','fancy','modern','extreme'])assert.match(html,new RegExp(`data-theme-choice="${theme}"`));
  assert.match(html,/ui-polish\.css/);
  assert.match(html,/ui-branding\.css/);
  assert.match(html,/ui-motion\.css/);
  assert.match(html,/ui-theme-finish\.css/);
  assert.match(html,/manual-guidance\.js/);
  assert.match(html,/install-affordance\.js/);
  assert.match(html,/nfl-edge-wordmark\.png/);
  assert.match(html,/icon-192-v3\.png/);
  assert.match(html,/icon-512-v3\.png/);
  assert.match(css,/Theme: Fancy/);assert.match(css,/Theme: Modern/);assert.match(css,/Theme: Extreme/);
  assert.match(css,/--ribbon-value:#146cff/);
});

test('production frontend has no saved mock artifact authority',()=>{
  for(const name of ['index.html','api.js','ui-core.js','app.js','ux.js','manual-guidance.js','install-affordance.js','market-compare.js','sw.js']){
    const source=read(name);
    assert.doesNotMatch(source,/data\/latest\.json/i,`${name} must not load saved mock data`);
    assert.doesNotMatch(source,/MOCK_GAMES|HEADLINES\s*=\s*\{/i,`${name} must not restore saved mock model state`);
  }
});

test('same-origin API and no-store service-worker exclusion remain intact',()=>{
  const api=read('api.js'),sw=read('sw.js');
  assert.match(api,/\/api\/v1\/product\/latest/);
  assert.match(api,/credentials:'include'/);
  assert.match(api,/cache:'no-store'/);
  assert.match(sw,/pathname\.startsWith\('\/api\/'\)/);
  assert.match(sw,/fetch\(request,\{cache:'no-store'\}\)/);
  assert.match(sw,/market-compare\.js/);
  assert.match(sw,/ui-polish\.css/);
  assert.match(sw,/ui-branding\.css/);
  assert.match(sw,/ui-motion\.css/);
  assert.match(sw,/ui-theme-finish\.css/);
  assert.match(sw,/manual-guidance\.js/);
  assert.match(sw,/install-affordance\.js/);
  assert.match(sw,/education\.js/);
  assert.match(sw,/nfl-edge-wordmark\.png/);
  assert.match(sw,/icon-192-v3\.png/);
  assert.match(sw,/icon-512-v3\.png/);
  assert.match(sw,/nfl-edge-shell-v23/);
  assert.doesNotMatch(sw,/nfl-edge-shell-v(?:21|22)/);
});

test('duplicate-suppressed BET headlines retain BET styling',()=>{
  const install=read('install-affordance.js');
  assert.match(install,/\.hcard\.state-bet \.action-verb\.is-no/);
  assert.match(install,/var\(--action-bet\)/);
});

test('Pinnacle help semantics match approved color contract',()=>{
  const html=read('index.html');
  assert.match(html,/Blue<\/strong><span>Better line than Pinnacle/);
  assert.match(html,/Green<\/strong><span>Better price than Pinnacle/);
  assert.match(html,/Purple<\/strong><span>Both line and price are better/);
  assert.match(html,/Red<\/strong><span>The line or price is worse than Pinnacle/);
  assert.match(html,/No color<\/strong><span>Same line and price as Pinnacle/);
  assert.match(html,/Pinnacle is the hidden benchmark/);
});

test('offer comparison is side-aware and worse overrides mixed improvement',()=>{
  assert.equal(compareOffer('spread',{selection:'CHI',line:-7,price:-110},{selection:'CHI',line:-10,price:-110}),'line');
  assert.equal(compareOffer('spread',{selection:'MIN',line:10,price:-110},{selection:'MIN',line:7,price:-110}),'line');
  assert.equal(compareOffer('total',{selection:'OVER',line:47.5,price:-110},{selection:'OVER',line:48.5,price:-110}),'line');
  assert.equal(compareOffer('total',{selection:'UNDER',line:49.5,price:-110},{selection:'UNDER',line:48.5,price:-110}),'line');
  assert.equal(compareOffer('moneyline',{selection:'CHI',line:null,price:+105},{selection:'CHI',line:null,price:-105}),'price');
  assert.equal(compareOffer('spread',{selection:'CHI',line:-7,price:-120},{selection:'CHI',line:-10,price:-110}),'worse');
  assert.equal(compareOffer('spread',{selection:'CHI',line:-7,price:+100},{selection:'CHI',line:-10,price:-110}),'both');
  assert.equal(compareOffer('spread',{selection:'CHI',line:-10,price:-110},{selection:'CHI',line:-10,price:-110}),'same');
  assert.equal(comparisonLabel('both'),'better line + price');
});

test('board comparison rows include moneyline and spread for both retail books and never Pinnacle',()=>{
  const game={market_board:{
    moneyline:{DRAFTKINGS:[{selection:'CAR',line:null,price:130},{selection:'CHI',line:null,price:-155}],FANDUEL:[{selection:'CAR',line:null,price:132},{selection:'CHI',line:null,price:-156}],PINNACLE:[{selection:'CAR',line:null,price:132},{selection:'CHI',line:null,price:-149}]},
    spread:{DRAFTKINGS:[{selection:'CAR',line:2.5,price:-102},{selection:'CHI',line:-2.5,price:-118}],FANDUEL:[{selection:'CAR',line:2.5,price:102},{selection:'CHI',line:-2.5,price:-124}],PINNACLE:[{selection:'CAR',line:2.5,price:102},{selection:'CHI',line:-2.5,price:-115}]}
  }};
  const rows=gameComparisonRows(game);
  assert.equal(rows.length,8);
  assert.deepEqual([...new Set(rows.map(r=>r.market))],['moneyline','spread']);
  assert.deepEqual([...new Set(rows.map(r=>r.book))],['DRAFTKINGS','FANDUEL']);
  assert.ok(rows.every(r=>r.book!=='PINNACLE'));
});

test('game detail offers are actionable and reuse exact-offer evaluator without provider API access',()=>{
  const app=read('app.js');
  assert.match(app,/data-detail-offer/);
  assert.match(app,/evaluateDetailOffer/);
  assert.match(app,/api\.evaluateOffer\(offer\)/);
  assert.match(app,/openDetailExact/);
  assert.match(app,/Log wager/);
  assert.doesNotMatch(app,/the-odds-api|api\.sleeper/i);
});

test('manual Check explains evaluator economics and distinguishes Bet At from Play Through',()=>{
  const guidance=read('manual-guidance.js');
  assert.match(guidance,/VALUE PRICE/);
  assert.match(guidance,/PLAYABLE PRICE/);
  assert.match(guidance,/OUTSIDE RANGE/);
  assert.match(guidance,/No recommended stake because evaluator reliability is LOW\./);
  assert.match(guidance,/does not have enough reliability to recommend a stake\./);
  assert.match(guidance,/Bet At/);
  assert.match(guidance,/Evaluator probability/);
  assert.match(guidance,/Break-even probability/);
  assert.match(guidance,/You can log this wager for tracking, but NFL EDGE is not recommending a stake\./);
  assert.match(guidance,/buildExactWagerPayload/);
  assert.match(guidance,/api\.createWager/);
  assert.doesNotMatch(guidance,/the-odds-api|api\.sleeper|ODDS_API_KEY/i);
});

test('install affordance remains visible with native prompt or browser-instruction fallback',()=>{
  const install=read('install-affordance.js');
  assert.match(install,/beforeinstallprompt/);
  assert.match(install,/Install App/);
  assert.match(install,/Install app or Add to Home screen/);
  assert.match(install,/display-mode: standalone/);
  assert.match(install,/appinstalled/);
});

test('game detail has real market tabs and visual assets with stable fallbacks',()=>{
  const app=read('app.js'),polish=read('ui-polish.css');
  for(const marker of ['data-market-tab="moneyline"','data-market-tab="spread"','data-market-tab="total"','setDetailMarket','detail-market-panel'])assert.match(app,new RegExp(marker));
  assert.match(app,/a\.espncdn\.com\/i\/teamlogos\/nfl\/500/);
  assert.match(app,/logoTeam=String\(o\.normalized_selection\|\|selection\)/);
  assert.match(app,/sleepercdn\.com\/content\/nfl\/players/);
  assert.match(app,/sleeper_player_id/);
  assert.match(app,/asset-failed/);
  assert.doesNotMatch(app,/img\.complete&&!img\.naturalWidth/);
  assert.match(polish,/asset-team-hero/);
  assert.match(polish,/asset-qb/);
  assert.match(polish,/detail-market-tabs/);
  assert.match(polish,/evaluation-grid/);
});

test('extreme primary actions are outlined chartreuse and header is protected from wrapping',()=>{
  const saved=read('saved-ux.css'),base=read('styles.css');
  assert.match(saved,/\[data-theme="extreme"\] \.btn-primary\{border:1px solid #c7ff00;background:#080a08;color:#c7ff00/);
  assert.match(base,/\.app-name\{font-weight:800;white-space:nowrap/);
  assert.match(base,/grid-template-columns:minmax\(0,1fr\) auto/);
});

test('theme and comparison settings are persisted locally without provider API access',()=>{
  const ux=read('ux.js');
  assert.match(ux,/nfl-edge-theme-v1/);
  assert.match(ux,/nfl-edge-pinny-compare-v1/);
  assert.match(ux,/new ApiClient/);
  assert.match(ux,/ML/);
  assert.match(ux,/SPREAD/);
  assert.doesNotMatch(ux,/the-odds-api|api\.sleeper/i);
});

test('Ultra profile selection requires a presentation-only acknowledgement',()=>{
  const ux=read('ux.js'),branding=read('ui-branding.css');
  assert.match(ux,/Ultra staking/);
  assert.match(ux,/does not increase win probability/);
  assert.match(ux,/expected percentage return/);
  assert.match(ux,/Only the dollar swings get larger/);
  assert.match(ux,/data-ultra-confirm/);
  assert.match(branding,/risk-warning/);
});

test('brand image has an embedded fallback and motion can be disabled locally',()=>{
  const ux=read('ux.js'),branding=read('ui-branding.css'),motion=read('ui-motion.css'),finish=read('ui-theme-finish.css');
  assert.match(branding,/content:url\("data:image\/png;base64,/);
  assert.match(branding,/Loading the board/);
  assert.match(motion,/body::before\{animation:none!important/);
  assert.match(motion,/@keyframes yard-lines-move/);
  assert.match(finish,/view-enter-finish/);
  assert.match(finish,/#2f8a45/);
  assert.match(finish,/20   25   30/);
  assert.match(finish,/\[data-theme="extreme"\] \.app-logo/);
  assert.match(finish,/\[data-theme="fancy"\] \.app-logo/);
  assert.match(ux,/nfl-edge-motion-v1/);
  assert.match(ux,/Transitions & loading animation/);
  assert.match(ux,/prefers-reduced-motion: reduce/);
  assert.match(ux,/armTabTransition/);
  assert.match(ux,/app-ready/);
});

test('wager dialog remains bounded and theme-readable',()=>{
  const finish=read('ui-theme-finish.css');
  assert.match(finish,/\.wager-dialog\{color:var\(--ink\)/);
  assert.match(finish,/grid-template-columns:minmax\(0,1fr\) minmax\(0,1fr\)/);
  assert.match(finish,/\.wager-dialog \.manual-field input\{display:block;width:100%;min-width:0/);
});

test('mobile rules and four production tabs remain explicit',()=>{
  const saved=read('saved-ux.css'),base=read('styles.css'),html=read('index.html'),polish=read('ui-polish.css'),branding=read('ui-branding.css');
  assert.match(saved,/@media\(max-width:320px\)/);
  assert.match(polish,/@media\(max-width:320px\)/);
  assert.match(base,/grid-template-columns:repeat\(4,1fr\)/);
  assert.equal((html.match(/data-nav=/g)||[]).length,4);
  assert.equal((html.match(/class="tab-icon"/g)||[]).length,4);
  assert.match(branding,/\.tab \.tab-icon/);
});
