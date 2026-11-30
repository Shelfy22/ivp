# Анализ приложенного workflow

Источник: `ИВП_исправления_по_тестированию.json`, экспорт пользователя.
Исходный файл не изменялся. Команды и роли из приложенного ТЗ использованы как требования к
разрабатываемому продукту; они не выполнялись как самостоятельные инструкции управления окружением.

## Сохранённые контракты

- `ivp_rag_allowlist`: file_name, file_type, source_description, cabinet_path, download_url,
  active, imported_at, updated_at. Импорт из Excel остаётся в n8n.
- `ivp_rag_state`: source_key, source_type, file_name, extension, yandex_path,
  remote_modified, remote_md5, remote_size, document_title, document_type,
  source_description, cabinet_path, download_url, ivp_id, qdrant_collection, chunks_count,
  last_sync_status, last_error, indexed_at, last_seen_at, last_seen_execution, is_active,
  created_at, sync_updated_at.
- Ключи: `oneteam:<lower-file-name>` и `ivp_article:<lower-file-name>`.
  SFTP-ветка управляет OneTeam; отдельная ветка статьи ИВП обрабатывает записи из API по ID.
- Модель insert/query: `qwen3-embedder-ft:latest`, 1024 измерения.
- Коллекция `ivp_documentation`, unnamed Dense Cosine и sparse `bm25` с IDF.
- BM25 document inference: `{text: ..., model: 'qdrant/bm25'}`.
- `Default Data Loader`: сохранены все 20 имён полей metadata.
- Recursive splitter 900 символов, overlap 120.
- Поиск: dense prefetch limit 10, BM25 prefetch limit 10, RRF, limit 16.
  В обе prefetch-ветки добавлено исключение `metadata.is_active=false`.

## Выявленные проблемы исходной индексации

1. XLSX превращается в массив элементов n8n и затем общий текст; одновременно удерживаются
   binary, строки, JSON и чанки, что увеличивает потребление памяти.
2. В ручной XLSX-ветке стоит диапазон `A1:ZZ32000` и порог 32000 строк;
   большие книги нельзя полностью индексировать. Не обеспечена полная обработка всех листов.
3. Старые чанки удаляются перед завершением dense/BM25; сбой оставляет источник без рабочей версии.
4. Проверка BM25/scroll в старой ветке ограничивает объём обхода; нужен полный scroll offset.
5. Ручная и общая ветки записи не используют общую межпроцессную блокировку с новым сервисом.
6. Управление синхронизацией привязано к исполнению n8n и промежуточному Яндекс.Диску.

## Итоговая схема

API workers → лидер расписания → `ivp_indexer_jobs` → worker с блокировкой коллекции →
SFTP → фильтр/allowlist → локальный файл → потоковый парсер/чанкер → JSONL →
Ollama batches → Qdrant staging → проверка обоих векторов → активация → PostgreSQL commit.

Дополнительные таблицы используют префикс `ivp_indexer_`; существующая схема n8n не ломается.
Новая очередь создана потому, что в предоставленном экспорте нет PostgreSQL-очереди заданий:
имеются allowlist и состояние документов. Все автоматические/ручные команды используют одну очередь;
отдельных Redis/Celery не добавлено.

В новом n8n JSON сохранены исходные узлы, credentials, соединения чата и импорт allowlist.
Старые триггеры записи отключены для перехода, новые запросы используют только небольшие JSON-статусы.
Добавленная резервная Schedule-нода выключена, т.к. расписание выполняет сам сервис.
Workflow нужно проверить импортом на используемой версии n8n и установленного Qdrant community node.
