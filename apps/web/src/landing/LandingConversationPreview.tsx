import { Bubble } from '@ant-design/x';
import { LandingChatProvider } from './LandingChatProvider';
import { Button } from '../components/ui/button';
import { useTranslation } from '../i18n';
import { factorExamples } from './examples';

export default function LandingConversationPreview({ onSelectFactor }: { onSelectFactor: (index: number) => void }) {
  const { t: translate } = useTranslation('landing');
  const t = translate('page', { returnObjects: true });
  return <LandingChatProvider>
    <Bubble.List autoScroll={false} items={[
      { key: 'question', role: 'user', placement: 'end', variant: 'filled', styles: { content: { padding: '10px 14px' } }, content: t.question },
      { key: 'answer', role: 'ai', variant: 'borderless', styles: { body: { width: '100%' }, content: { padding: 0 } }, content: <>
        <p>{t.answer}</p>
        <div className="qh-preview-metrics">{factorExamples.map((item, index) =>
          <Button variant="secondary" key={item.key} onClick={() => onSelectFactor(index)}>
            <span>{t[item.key]} · {t.rankFive}</span><strong>{item.fiveDay}</strong>
          </Button>)}
        </div>
      </> },
    ]} />
  </LandingChatProvider>;
}
