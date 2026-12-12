import React, {useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {HeroUIProvider, Button, Card, Chip} from '@heroui/react';
import './style.css';
import {exportFreshness, nextFreshnessDelay, validSnapshot} from './validate-snapshot.js';

const messages = {
  en:{subtitle:'Project workspace', refresh:'Refresh snapshot', lang:'Русский', dark:'Dark', light:'Light', overview:'Project overview', captured:'Snapshot read', freshness:'Read times do not indicate when state changed. This is not live activity.', loading:'Loading snapshot…', failed:'Refresh failed. The previous snapshot remains visible.', tasks:'Tasks', roles:'Agent roles', harness:'Harness', status:'Data availability', empty:'Nothing to show', observed:'Read attempted', release:'Fabric release', client:'Client', unavailable:'Data unavailable', unknown:'Unknown', available:'Available', unsupported:'Unsupported', error:'Error', project:'Project', note:'A read-only view of the available Fabric project data.', lifecycle:'Lifecycle records', guards:'Guard records', next:'Next action', recordStatus:'Recorded status', kind:'Record kind', recorded:'Recorded at'},
  ru:{subtitle:'Рабочее пространство проекта', refresh:'Обновить снимок', lang:'English', dark:'Тёмная', light:'Светлая', overview:'Обзор проекта', captured:'Снимок прочитан', freshness:'Время чтения не показывает время изменения состояния. Это не данные в реальном времени.', loading:'Загрузка снимка…', failed:'Обновить снимок не удалось. Показан предыдущий снимок.', tasks:'Задачи', roles:'Роли агентов', harness:'Harness', status:'Доступность данных', empty:'Нет данных для отображения', observed:'Попытка чтения', release:'Версия Fabric', client:'Клиент', unavailable:'Данные недоступны', unknown:'Неизвестно', available:'Доступно', unsupported:'Не поддерживается', error:'Ошибка', project:'Проект', note:'Доступные данные проекта Fabric в режиме только для чтения.', lifecycle:'Записи состояния задачи', guards:'Записи Guard', next:'Следующий шаг', recordStatus:'Записанный статус', kind:'Тип записи', recorded:'Время записи'}
};
const stored = (key, fallback) => { try { return localStorage.getItem(key) || fallback; } catch { return fallback; } };
const save = (key, value) => { try { localStorage.setItem(key,value); } catch {} };
const roleDescriptionsRu = {orchestrator:'Координирует состояние задачи и делегирование.',explore:'Составляет карты использования и зависимостей на основе доказательств.',plan:'Готовит ограниченные планы реализации и проверки.',opponent:'Независимо проверяет доказательства и планы, не расширяя границы.',dev:'Реализует утверждённые изменения.',review:'Проверяет изменения по доказательствам и критериям приёмки.',validation:'Проверяет заявленные контракты и утверждения, когда эта возможность включена.',maintenance:'Изучает ограниченные локальные предложения по обслуживанию Harness.'};
const token = window.location.hash.slice(1) || (() => { try { return sessionStorage.getItem('fabric-session') || ''; } catch { return ''; } })();
try { if (token) sessionStorage.setItem('fabric-session',token); } catch {}
history.replaceState(null,'',window.location.pathname);
function App(){
  const [lang,setLang]=useState(()=>stored('fabric-language','en')==='ru'?'ru':'en');
  const [theme,setTheme]=useState(()=>stored('fabric-theme','light')==='dark'?'dark':'light');
  const [data,setData]=useState(null),[error,setError]=useState(false),[loading,setLoading]=useState(false);
  const [clockNow,setClockNow]=useState(()=>Date.now());
  const t=messages[lang];
  const exportLabels=lang==='ru'?{note:'Обновление читает существующий экспорт; новый экспорт не запускается.', fresh:'Экспорт младше 24 часов', stale:'Экспорт устарел (24 часа или более)', unknown:'Свежесть экспорта неизвестна', age:'Возраст экспорта'}:{note:'Refresh rereads an existing export; it does not create one.', fresh:'Export is less than 24 hours old', stale:'Export is stale (24 hours or more)', unknown:'Export freshness unknown', age:'Export age'};
  useEffect(()=>{document.documentElement.classList.toggle('dark',theme==='dark');document.documentElement.lang=lang;save('fabric-language',lang);save('fabric-theme',theme)},[lang,theme]);
  const refresh=async()=>{setLoading(true);setError(false);try{const r=await fetch('/api/snapshot',{headers:{'X-Fabric-Session':token},cache:'no-store'});if(!r.ok)throw Error();const next=await r.json();if(!validSnapshot(next))throw Error();setData(next);setClockNow(Date.now())}catch{setError(true);setClockNow(Date.now())}finally{setLoading(false)}};
  useEffect(()=>{refresh()},[]);
  const sources=data?.sources || {}, project=sources.project?.data;
  useEffect(()=>{
    const delay=sources.lifecycle?.status==='available'?nextFreshnessDelay(sources.lifecycle.observed_at,clockNow):null;
    if(delay===null)return;
    const timer=setTimeout(()=>setClockNow(Date.now()),delay);
    const visible=()=>{if(document.visibilityState==='visible')setClockNow(Date.now())};
    document.addEventListener('visibilitychange',visible);
    return ()=>{clearTimeout(timer);document.removeEventListener('visibilitychange',visible)};
  },[sources.lifecycle?.status,sources.lifecycle?.observed_at,clockNow]);
  const time=(s)=>{const date=typeof s==='string'?new Date(s):null;return date && !Number.isNaN(date.getTime())?date.toLocaleString(lang==='ru'?'ru-RU':'en-US'):t.unknown};
  const freshness=(s)=>{const age=exportFreshness(s,clockNow);return age.state==='unknown'?exportLabels.unknown:`${exportLabels[age.state]} · ${exportLabels.age}: ${age.ageMinutes} ${lang==='ru'?'мин':'min'}`};
  const state=(source)=>source?.status==='available' ? t.available : `${t[source?.status] || t.unavailable}${source?.reason ? ` · ${source.reason}` : ''}`;
  const list=(source,render)=>source?.status==='available' && Array.isArray(source.data) ? (source.data.length ? <div className="items">{source.data.map(render)}</div>:<p className="muted notice">{t.empty}</p>) : <p className="muted notice">{source?.status==='available'?t.unknown:state(source)}</p>;
  const records=(source, taskId, render)=>source?.status==='available' && Array.isArray(source.data) && source.data.every(x=>x && typeof x==='object' && typeof x.task_id==='string') ? list({...source,data:source.data.filter(x=>x.task_id===taskId)},render) : <p className="muted notice">{source?.status==='available'?t.unknown:state(source)}</p>;
  const value=(x)=>typeof x==='string' && x.length?x:t.unknown;
  return <div className="shell"><header className="topbar"><div className="brand"><img src="/logo.png" alt=""/><div><div className="eyebrow">Agent Fabric</div><h1>Command Center</h1><div className="muted">{t.subtitle}</div></div></div><div className="actions"><Button size="sm" variant="flat" onPress={()=>setLang(lang==='en'?'ru':'en')}>{t.lang}</Button><Button size="sm" variant="flat" onPress={()=>setTheme(theme==='light'?'dark':'light')}>{theme==='light'?t.dark:t.light}</Button><Button size="sm" color="primary" onPress={refresh} isDisabled={loading}>{t.refresh}</Button></div></header>
    <section className="hero"><div className="eyebrow">{t.overview}</div><h2>{project?.name || t.project}</h2><p className="muted">{t.note} {exportLabels.note}</p>{project && <p className="muted">{t.client}: {project.client} · {t.release}: {project.release}</p>}<p className="muted notice">{t.captured}: {time(data?.captured_at)} · {t.freshness}</p>{sources.lifecycle?.status==='available' && <p className="muted">{freshness(sources.lifecycle.observed_at)}</p>}</section>
    {loading && <p role="status">{t.loading}</p>}{error && <p role="alert">{data?t.failed:t.unavailable}</p>}
    {data && <main className="grid"><Card className="panel"><h2>{t.tasks}</h2>{list(sources.tasks,(x)=><div className="item" key={x.id}><b>{x.title}</b><div className="muted">{x.id} · {x.work_class}</div><h3>{t.lifecycle}</h3>{records(sources.lifecycle,x.id,(r,i)=><div className="item" key={i}><div>{t.recordStatus}: {value(r.status)}</div><div>{t.next}: {value(r.next_action)}</div><div className="muted">{t.recorded}: {time(r.recorded_at)}</div></div>)}<h3>{t.guards}</h3>{records(sources.guards,x.id,(r,i)=><div className="item" key={i}><div>{t.kind}: {value(r.kind)}</div><div>{t.recordStatus}: {value(r.status)}</div><div className="muted">{t.recorded}: {time(r.recorded_at)}</div></div>)}</div>)}</Card><Card className="panel"><h2>{t.roles}</h2>{list(sources.roles,(x)=><div className="item" key={x.id}><b>{x.persona}</b><div className="muted">{lang==='ru'?(roleDescriptionsRu[x.id]||x.purpose):x.purpose}</div></div>)}</Card><Card className="panel"><h2>{t.harness}</h2><p className="muted notice">{state(sources.harness)}</p>{sources.harness?.status==='available' && <div className="muted"><p>{t.observed}: {time(sources.harness.observed_at)}</p><p>Window: {sources.harness.data.snapshot_start}–{sources.harness.data.snapshot_end}</p><p>SHA-256: {sources.harness.data.snapshot_sha256}</p></div>}</Card><Card className="panel"><h2>{t.status}</h2><div className="items">{Object.entries(sources).map(([key,value])=><div className="item" key={key}><span className="badge">{key}</span><div className="muted">{state(value)} · {t.observed}: {time(value.observed_at)}</div></div>)}</div></Card></main>}</div>;
}
createRoot(document.getElementById('root')).render(<HeroUIProvider><App/></HeroUIProvider>);
