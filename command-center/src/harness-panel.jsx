import React from 'react';
import {Card} from '@heroui/react';

const labels = {
  en: {title:'Harness', observed:'Read attempted', generated:'Input generated', window:'Signal window (bytes)', signals:'Signals', empty:'No signals in this window.', older:'Signals are unavailable in this snapshot version.', shown:'shown', category:'Category', at:'Recorded at', task:'Task', artifact:'Evidence reference', note:'Signals are pointers to evidence, not proof. This snapshot is not a retrospective report.', report:'Retrospective reports: unavailable; this view has no supported report discovery.', actions:'Refresh reads the snapshot; it does not run an agent or save a report. A retrospective requires a separate Socrates workflow, Kepler review and a human decision. Closing requires their artifacts and a matching snapshot; it advances the cursor.'},
  ru: {title:'Harness', observed:'Попытка чтения', generated:'Входные данные созданы', window:'Окно сигналов (байты)', signals:'Сигналы', empty:'В этом окне нет сигналов.', older:'Сигналы недоступны в этой версии снимка.', shown:'показано', category:'Категория', at:'Время записи', task:'Задача', artifact:'Ссылка на свидетельство', note:'Сигналы указывают на свидетельства и сами по себе не являются доказательством. Это не отчёт ретроспективы.', report:'Отчёты ретроспективы недоступны: поддерживаемый поиск отчётов в этом представлении отсутствует.', actions:'Обновление читает снимок и не запускает агента и не сохраняет отчёт. Для ретроспективы нужны отдельный процесс Socrates, проверка Kepler и решение человека. Закрытие требует их артефакты и соответствующий снимок; оно продвигает курсор.'}
};

export function HarnessPanel({source, lang, state, time}) {
  const t = labels[lang] || labels.en;
  const data = source?.data;
  return <Card className="panel"><h2>{t.title}</h2><p className="muted notice">{state(source)}</p>
    {source?.status === 'available' && <>
      <p className="muted">{t.observed}: {time(source.observed_at)} · {t.generated}: {time(data.generated_at)}</p>
      <p className="muted">{t.window}: {data.snapshot_start}–{data.snapshot_end}</p>
      <p className="muted">SHA-256: {data.snapshot_sha256}</p>
      <h3>{t.signals}</h3>
      {data.signals === undefined ? <p className="muted">{t.older}</p> : data.signals.length === 0 ? <p className="muted">{t.empty}</p> : <><p className="muted">{data.signals.length} / {data.signal_count} {t.shown}</p><div className="items">{data.signals.map((signal, i) => <div className="item" key={i}><b>{t.category}: {signal.category}</b><div>{t.at}: {time(signal.at)}</div>{signal.task_id && <div>{t.task}: {signal.task_id}</div>}{signal.artifact && <div>{t.artifact}: {signal.artifact}</div>}</div>)}</div></>}
    </>}
    <p className="muted">{t.note}</p><p className="muted">{t.report}</p><p className="muted">{t.actions}</p>
    <p className="muted"><code>harness review</code> / <code>harness retrospective-input</code> — {lang === 'ru' ? 'чтение входных данных' : 'read input'}; <code>harness close-retrospective</code> — {lang === 'ru' ? 'изменяет курсор после проверки условий' : 'updates the cursor after prerequisites are met'}.</p>
  </Card>;
}
