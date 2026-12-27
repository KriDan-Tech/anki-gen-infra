# infra

## SMTP Grafana (metrics-2, 2026-12-27)

Роль [prometheus_grafana](../../../ansible/roles/prometheus_grafana/) задаёт параметры в
`defaults/main.yml`. SMTP выключен по умолчанию. Пример переопределений
в inventory для `ecb-metrics` (замените адреса и задайте секрет через Vault):

```yaml
grafana_smtp_enabled: true
grafana_smtp_host: "smtp.example.org:587"
grafana_smtp_user: "grafana@example.org"
grafana_smtp_password: "{{ vault_grafana_smtp_password }}"
grafana_smtp_from_address: "grafana@example.org"
grafana_smtp_from_name: "Grafana Monitoring"
grafana_smtp_starttls_policy: "MandatoryStartTLS"
grafana_smtp_skip_verify: false
```

Можно вместо ссылки на переменную зашифровать сам `grafana_smtp_password`
через `ansible-vault encrypt_string --name grafana_smtp_password` с вводом через
stdin. Не передавайте пароль в командной строке и не коммитьте его открытым.
Если нужны клиентские сертификаты, пути должны быть доступны внутри Grafana;
роль не доставляет сертификаты.

По исходникам `tasks/main.yml` и шаблонам `grafana-smtp.env.j2` и
`docker-compose.yml.j2` при включении SMTP только Grafana получает
`{{ metrics_dir }}/grafana-smtp.ansible.env` через `env_file` с
[`format: raw`](https://github.com/docker/compose/releases/tag/v2.30.0)
(Compose ≥ 2.30.0). На узле пароль доступен в открытом виде в файле
root:root 0600 и через Docker API. Значения однострочные. Не публикуйте
вывод `docker compose config` или `docker inspect`.

Если ранее настраивали SMTP вручную, перед переходом уберите только
дублирующиеся настройки Grafana из Compose override. Роль не редактирует
пользовательский override. Запуск из `ansible/`:
`ansible-playbook playbooks/prometheus-grafana.yml --tags prometheus_grafana`.
Текущий `recreate: always` пересоздаёт **оба** контейнера. Не меняйте проект
Compose и не удаляйте именованный том `grafana_data`. Получателей задают
в Grafana → Contact points → Email → Test. Отправка на сервере не проверялась.

## Внешние проверки Blackbox (metrics-2, 2026-12-27)

В роли `prometheus_grafana` задача `Deploy prometheus config` использует
[отдельный шаблон Blackbox](../../../ansible/roles/prometheus_grafana/templates/prometheus-blackbox.yml.j2).
Он включает исходный `prometheus.yml.j2` без изменений и продолжает список
`scrape_configs` в конце файла. Обычные цели `prometheus_targets` не меняются.
Имя `blackbox-probe` зарезервировано для запросов к `/probe`, а не к `/metrics`.

Параметры по умолчанию можно переопределить в inventory для `ecb-metrics`:

```yaml
blackbox_exporter: "10.44.0.2:9115"
blackbox_targets:
  - host: ecb.tonzer.ru
    modules: [http_2xx, icmp]
  - host: devecb.tonzer.ru
    modules: [http_403, icmp]
  - host: mail.ecb.tonzer.ru
    modules: [http_403]
  - host: ecb.tonzer.ru/billing-admin
    modules: [http_403]
```

Указывайте домен без схемы. Путь допустим только для целей без ICMP.
Если inventory задаёт `blackbox_targets`, он заменяет весь список.
Для каждой HTTPS-цели выберите один модуль. Для dev-стенда, почты и админки ожидается
прямой ответ 403 с внешнего узла, без перехода по редиректам. Это проверка
ограничения доступа, а не работоспособности приложения за ним. В nginx для
`/billing-admin` действует `ADMIN_ALLOWED_CIDR` (`proxy/templates/default.conf.template`).

До применения роли добавьте в существующий раздел `modules` внешнего
[Blackbox Exporter v0.27.0](https://github.com/prometheus/blackbox_exporter/blob/v0.27.0/CONFIGURATION.md)
соседний с `http_2xx` модуль и перечитайте конфигурацию экспортёра:

```yaml
  http_403:
    prober: http
    timeout: 10s
    http:
      preferred_ip_protocol: ip4
      valid_status_codes: [403]
      follow_redirects: false
      fail_if_not_ssl: true
```

Каждые 30 с Prometheus запрашивает у экспортёра проверку каждого выбранного
модуля (тайм-аут опроса 12 с). Для `http_2xx` и `http_403` добавляется `https://`.
В Grafana используйте `probe_success{job="blackbox-probe"}`, метки `instance`
и `target` содержат цель, `protocol` — `https` или `icmp`. Значение 0 означает
неуспешную пробу; `up` отражает успешность сбора метрик. Для отключения
только этих проверок задайте `blackbox_targets: []`. Описание по исходникам,
не подтверждение развёртывания или доступности целей.

## Экспортёры на узле приложения (metrics-2, 2026-12-27)

В [Compose](../../../docker-compose.yml) cAdvisor v0.62.0 публикует порт 8080
как 9090 на хосте без `privileged`. Node Exporter v1.13.1 использует сеть
и PID-пространство хоста, читает корневую ФС через `/host` и слушает 9091
напрямую, без `ports`. В LXC хост для Docker — сам контейнер LXC, не Proxmox.

По умолчанию оба экспортёра слушают на всех IPv4-интерфейсах. Для привязки
к частному адресу задайте `EXPORTERS_BIND_IP` в окружении Compose, например
`192.168.0.115`, если адрес принадлежит этому узлу. Это не фильтр по IP
источника: доступ к обоим портам следует ограничить на сетевом уровне
сервером Prometheus. Доступность метрик на узле не проверялась.

## WireGuard для Blackbox Exporter (metrics-2, 2026-12-26)

Отдельный [плейбук](../../../ansible/playbooks/wireguard-precreate.yml) запускает
[роль wireguard-precreate](../../../ansible/roles/wireguard-precreate/README.md)
только на `ecb-metrics`. По исходникам, отсутствие `/etc/wireguard/ecb-metrics.conf`
означает ротацию обеих пар ключей и замену `blackbox.conf`. Для генерации нужен
публичный адрес сервера в `wireguard_precreate_endpoint_host`. Новый клиентский
конфиг передают защищённым каналом отдельно. При наличии серверного файла
генерация пропускается, запуск серверного туннеля и автозапуск проверяются
при каждом применении. Обычный деплой, firewall и внешний VPS роль не меняет.
Фактическое состояние серверов и доступность туннеля не проверялись.

## Владение и эксплуатационные контексты
Сборка локального polyrepo: compose, Postgres, RabbitMQ, volumes, reverse proxy, automation/ACME и VM-only tooling. Соседние contexts (infra, ansible, proxy) имеют свои operating boundary; документация запуска — в `infra/README.md`.

## Prometheus: цели опроса (2026-12-26, по исходникам)
В роли `infra/ansible/roles/prometheus_grafana/` список `prometheus_targets` задан в `defaults/main.yml`. Для каждого элемента `templates/prometheus.yml.j2` создаёт отдельную задачу опроса: `job_name` — уникальное имя, `target` — адрес в формате `host:port`. Имя `prometheus` занято самомониторингом. Чтобы оставить только его, задайте `prometheus_targets: []` и `blackbox_targets: []`. Для опроса Traefik добавьте его в список явно. Доступность целей не проверялась.

## Наблюдаемая реализация (2026-11-18)
`infra/.env.example` содержит общий SMTP contract; default `infra/docker-compose.yml` передаёт значения Keycloak для ручного compare, но realm JSON остаётся baked-in из `auth-keycloak/Dockerfile`. Для first import доступен `auth-keycloak/provision-smtp.py --prepare-import` и отдельный необязательный `infra/docker-compose.smtp-import.yml`: оператор явно готовит protected runtime export и передаёт overlay в Compose. Bind скрывает baked-in import directory только в таком запуске; default dev flow и Ansible automation не затронуты. Генерация не вызывает Keycloak Admin/SMTP и не отправляет тестовое письмо; существующий realm повторным импортом не обновляется. Runtime/deployed config не проверялся. `--check` по-прежнему аутентифицируется и читает realm; возможны session/audit side effects, конфигурация и доставка не меняются. Явный `--apply` использует kcadm из выбранного Compose service и не меняет Compose или Ansible defaults.

## Наблюдаемая реализация (2026-11-16)
Осмотрены `infra/docker-compose.yml`, README, proxy/Ansible/ACME assets (2026-11-16). Локальная ветка `feat/source-durable-progress-2026-11-16` @ed686b5; untracked служебные .serena не включены. Checked-in compose/Ansible — описание желаемой конфигурации, не доказательство того, что deployed. Версии контейнеров закреплены в самих manifests; не выводить operational state из тега образа.

## Утверждённая цель
Инфраструктура обеспечивает backend dependencies и изолированный путь проверки; дальнейшие runtime checks выполняются только на docker-vm. Отдельно учитывать локальные и production credentials/volumes, не переносить секреты в docs.

## Разрывы и неизвестное
Эта документационная задача не выполняла runtime actions. Deployment, DNS, firewall, сертификат, реальные volumes и точные production versions остаются неизвестны; не запускать изменения операционной среды.

## Практическая навигация (осмотр 2026-11-16)
[infra/docker-compose.yml](../../infra/docker-compose.yml) определяет local assembled services, build contexts, networks, volumes и environment wiring; [infra/.env.example](../../infra/.env.example) перечисляет config names/sample placeholders, но не реальные секреты. Reverse proxy, ACME и deployment automation находятся в `infra/` и `infra/ansible/`; checked-in configuration не тождественна deployed environment.

Поддерживающий вход: [README](../../infra/README.md), [Compose](../../infra/docker-compose.yml), [Postgres initialization context](../../infra/postgres/README.md), [vNext full-stack handoff](../../infra/docs/task043-vnext-fullstack-handoff.md). При изменении wiring сверять соответствующие service build contexts и deployment-specific role; в рамках этого справочника никаких операций с окружением не выполнялось.

## Task065 — notification wiring, source-only 2026-11-19

Источники: `infra/docker-compose.yml`, `.env.example`,
`ansible/roles/app/{defaults/main.yml,tasks/preparation.yml,tasks/docker.yml}`,
`postgres/init/01-databases.sh`.
app_repos включает remote `git@github.com:KriDan-Tech/anki-gen-notification.git`;
Compose context ровно `./anki-gen-notification`. Git clone на controller
become:false, optional per-repo key_file также controller-side, затем synchronize
в /srv/myapp. Target SSH identity не доказывает доступ controller к private remote.

Уточнение владельца 2026-11-19: выбран чистый запуск стенда с нуля.
Базу `notification_sandbox_db` и роль создаёт тот же create_service_db в общем
postgres/init/01-databases.sh, что остальные service DBs, только при пустом
postgres-data. Отдельные notification DB script/mount и два предварительных
PostgreSQL-start/DB-provision tasks Ansible удалены; обычный build/start и proxy
restart сохранены. Existing volumes автоматически не дополняются и не очищаются.
Known deployed deck V1 mismatch остаётся историческим caveat для reuse старой БД,
а не требованием repair при чистом запуске; Flyway repair не добавлен.
Internal notification без public send API/port, dedicated directory secret и shared
SMTP7 contract. Keycloak не startup/health dependency: outage откладывает jobs
с bounded retries, не мешает wait. External SMTP требует TLS, all-empty settings
явно выбирают internal Mailpit.

RabbitMQ named data volume и stable hostname добавлены для durable queues при recreation;
для существующего broker переход с container-local storage требует отдельной
operator migration оценки до rollout (новый volume скрывает старые данные).
Postgres17/RabbitMQ4 — major tags, не exact patches.
Ни runtime, ни deployment, ни provisioning/send не выполнялись.

## CPU source-service — решение 2026-11-19

Источник: `infra/docker-compose.yml`. По решению владельца лимит `cpus`
у source-service удалён; переменная `SOURCE_CPU_BUDGET` больше не используется.
Сервис разделяет доступный CPU Docker-хоста с остальными контейнерами без собственной
CPU-квоты. Настройки потоков OCR не менялись. Ansible копирует общий Compose-файл.
Статическая правка; повторный запуск/deployment не выполнялся.

## SMTP selected-instance recovery — source-only 2026-11-19

`auth-keycloak/provision-smtp.py` разрешает HTTP из selected Compose keycloak
published8080 того же project/env/compose context, что kcadm exec. Требуются один
running instance, один loopback binding (127.0.0.1 или [::1]) и local Unix-socket
Docker daemon. Fixed8180 fallback отсутствует; текущий infra binding
127.0.0.1:8180:8080 совместим без изменения Compose/Ansible defaults.
Relative paths project-relative; inherited SMTP interpolation сохраняется.
Nonempty DOCKER_HOST + DOCKER_CONTEXT одновременно запрещены до Compose/auth;
разрешён каждый отдельно (local Unix socket) либо verified current local context.
Version proof — selected container kc.sh --version, не privileged REST serverinfo.

JWT role gate удалён: actual intended update авторизует Keycloak server.
Short-token fences, ordinary full GET-merge-PUT, full nonSMTP comparison и
postlaunch uncertainty сохранены. Opt-in integration source создаёт только свои
unique projects/volumes и fake SMTP, не использует production .env/credentials,
не вызывает send endpoints, проверяет private stored password и scoped cleanup.
На docker-vm Python3.12.3 все38 focused regressions прошли;4 protected-filesystem
cases skipped из-за отсутствия root/sudo.13 integration cases не запускались
(root требуется); Docker29.9.3/Compose5.7.0 подтверждены. Image digest и runtime/
integration-cleanup outcomes пока неизвестны.
[API evidence и permitted-executor handoff](https://github.com/KriDan-Tech/anki-gen-auth-keycloak/blob/main/docs/smtp-api-verification.md).
