import React, {useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {HeroUIProvider, Button, Card, Chip} from '@heroui/react';
import './style.css';

const messages = {
  en:{subtitle:'Project workspace', refresh:'Refresh snapshot', lang:'Русский', dark:'Dark', light:'Light', overview:'Project overview', captured:'Snapshot captured', freshness:'Source freshness is unknown. This is not live activity.', loading:'Loading snapshot…', failed:'Unable to load the snapshot. Refresh or restart Command Center.', tasks:'Tasks', roles:'Agent roles', harness:'Harness', status:'Data availability', empty:'Nothing to show', observed:'Observed', release:'Fabric release', client:'Client', unavailable:'Data unavailable', unknown:'Unknown', available:'Available', unsupported:'Unsupported', error:'Error', project:'Project', note:'A read-only view of the available Fabric project data.'},
  ru:{subtitle:'Рабочее пространство проекта', refresh:'Обновить снимок', lang:'English', dark:'Тёмная', light:'Светлая', overview:'Обзор проекта', captured:'Снимок получен', freshness:'Актуальность источников неизвестна. Это не данные в реальном времени.', loading:'Загрузка снимка…', failed:'Не удалось загрузить снимок. Обновите страницу или перезапустите Command Center.', tasks:'Задачи', roles:'Роли агентов', harness:'Harness', status:'Доступность данных', empty:'Нет данных для отображения', observed:'Проверено', release:'Версия Fabric', client:'Клиент', unavailable:'Данные недоступны', unknown:'Неизвестно', available:'Доступно', unsupported:'Не поддерживается', error:'Ошибка', project:'Проект', note:'Доступные данные проекта Fabric в режиме только для чтения.'}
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
  const t=messages[lang];
  useEffect(()=>{document.documentElement.classList.toggle('dark',theme==='dark');document.documentElement.lang=lang;save('fabric-language',lang);save('fabric-theme',theme)},[lang,theme]);
  const refresh=async()=>{setLoading(true);setError(false);try{const r=await fetch('/api/snapshot',{headers:{'X-Fabric-Session':token},cache:'no-store'});if(!r.ok)throw Error();const next=await r.json();if(next.schema_version!==1)throw Error();setData(next)}catch{setError(true)}finally{setLoading(false)}};
  useEffect(()=>{refresh()},[]);
  const sources=data?.sources || {}, project=sources.project?.data;
  const time=(s)=>s?new Date(s).toLocaleString(lang==='ru'?'ru-RU':'en-US'):t.unknown;
  const state=(source)=>source?.status==='available' ? t.available : `${t[source?.status] || t.unavailable}${source?.reason ? ` · ${source.reason}` : ''}`;
  const list=(source,render)=>source?.status==='available' ? (source.data?.length ? <div className="items">{source.data.map(render)}</div>:<p className="muted notice">{t.empty}</p>) : <p className="muted notice">{state(source)}</p>;
  return <div className="shell"><header className="topbar"><div className="brand"><img src="/logo.png" alt=""/><div><div className="eyebrow">Agent Fabric</div><h1>Command Center</h1><div className="muted">{t.subtitle}</div></div></div><div className="actions"><Button size="sm" variant="flat" onPress={()=>setLang(lang==='en'?'ru':'en')}>{t.lang}</Button><Button size="sm" variant="flat" onPress={()=>setTheme(theme==='light'?'dark':'light')}>{theme==='light'?t.dark:t.light}</Button><Button size="sm" color="primary" onPress={refresh} isDisabled={loading}>{t.refresh}</Button></div></header>
    <section className="hero"><div className="eyebrow">{t.overview}</div><h2>{project?.name || t.project}</h2><p className="muted">{t.note}</p>{project && <p className="muted">{t.client}: {project.client} · {t.release}: {project.release}</p>}<p className="muted notice">{t.captured}: {time(data?.captured_at)} · {t.freshness}</p></section>
    {loading && <p role="status">{t.loading}</p>}{error && <p role="alert">{t.failed}</p>}
    {data && <main className="grid"><Card className="panel"><h2>{t.tasks}</h2>{list(sources.tasks,(x)=><div className="item" key={x.id}><b>{x.title}</b><div className="muted">{x.id} · {x.work_class}</div></div>)}</Card><Card className="panel"><h2>{t.roles}</h2>{list(sources.roles,(x)=><div className="item" key={x.id}><b>{x.persona}</b><div className="muted">{lang==='ru'?(roleDescriptionsRu[x.id]||x.purpose):x.purpose}</div></div>)}</Card><Card className="panel"><h2>{t.harness}</h2><p className="muted notice">{state(sources.harness)}</p>{sources.harness?.status==='available' && <div className="muted"><p>{t.observed}: {time(sources.harness.observed_at)}</p><p>Window: {sources.harness.data.snapshot_start}–{sources.harness.data.snapshot_end}</p><p>SHA-256: {sources.harness.data.snapshot_sha256}</p></div>}</Card><Card className="panel"><h2>{t.status}</h2><div className="items">{Object.entries(sources).map(([key,value])=><div className="item" key={key}><span className="badge">{key}</span><div className="muted">{state(value)} · {t.observed}: {time(value.observed_at)}</div></div>)}</div></Card></main>}</div>;
}
createRoot(document.getElementById('root')).render(<HeroUIProvider><App/></HeroUIProvider>);
