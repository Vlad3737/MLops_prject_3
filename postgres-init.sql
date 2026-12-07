-- одна инстанция PostgreSQL, раздельные базы:
--   agent      — диалоги, запросы, память (источник истины), предложения, журнал LLM/инструментов
--   domain     — состояние учебного HTTP-сервиса NimbusDesk
--   agent_test — для make test, чтобы тесты не трогали рабочие данные
CREATE DATABASE agent;
CREATE DATABASE domain;
CREATE DATABASE agent_test;
