import styles from './Topbar.module.css';

interface TopbarProps {
  title: string;
  subtitle?: string;
}

export default function Topbar({ title, subtitle }: TopbarProps) {
  return (
    <div className={styles.topbar}>
      <div className={styles.left}>
        <h1>{title}</h1>
        {subtitle && <span className={styles.sub}>{subtitle}</span>}
      </div>
    </div>
  );
}
