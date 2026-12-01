# Подключение агентов к 1C Buddy

[Claude Code](#claude-code) · [ZCode](#zcode) · [DeepSeek Harness](#deepseek-harness) · [Kilo Code](#kilo-code)

## Настройки шлюза

Для работы агентов с инструментами запустите HTTP-шлюз в режиме Public. Добавьте эти значения к настройкам шлюза и подставьте свой сгенерированный ключ. Ключ Напарника задаётся в `ONEC_AI_TOKEN` на стороне шлюза. Агент получает значение `OPENAI_COMPAT_API_KEY`. [Настройка шлюза и генерация ключа](README_FULL.md#конфигурация)

```dotenv
ONEC_AI_API_MODE=public
OPENAI_COMPAT_API_KEY=<ключ шлюза>
PUBLIC_MODEL_ID=1c-buddy
```

Для Docker Compose внесите значения в `.env` и примените их командой `docker compose up -d`. Если модель на шлюзе переименована, укажите значение `PUBLIC_MODEL_ID` во всех полях модели в выбранном примере.

В примерах шлюз и агент работают на одной машине. Для удалённого шлюза замените `http://localhost:6002` на его адрес, доступный машине с агентом, например `https://buddy.example.org`. Сохраните суффикс пути из таблицы.

### Протоколы и Base URL

| Клиент | Anthropic Messages · `POST /v1/messages` | OpenAI Chat Completions · `POST /v1/chat/completions` | OpenAI Responses · `POST /v1/responses` |
|---|---|---|---|
| Claude Code | `http://localhost:6002` | — | — |
| ZCode | `http://localhost:6002` | `http://localhost:6002/v1` | `http://localhost:6002/v1` |
| DeepSeek Harness | `http://localhost:6002` | `http://localhost:6002/v1` | `http://localhost:6002/v1` |
| Kilo Code | `http://localhost:6002/v1` | `http://localhost:6002/v1` | `http://localhost:6002/v1` |

Таблица рассчитана на режим Public. В EDT шлюз предоставляет OpenAI Chat Completions для текстовых ответов. [Доступность API по режимам](README_FULL.md#доступность-api-по-режимам)

### Размер контекста

В примерах указано `384000` токенов. Это размер окна, который Напарник вернул в проверенном подключении Public. Используйте фактическое значение `max_context_length` для своего подключения. Его также можно увидеть в админке в карточке беседы Public как второе число рядом с UUID. `GET /v1/models` сообщает ID модели. Размер окна укажите в настройках агента ниже.

## Claude Code

Claude Code подключается по **Anthropic Messages**. Укажите адрес шлюза в `ANTHROPIC_BASE_URL` и сам ключ шлюза в `ANTHROPIC_AUTH_TOKEN`. Переменная `CLAUDE_CODE_MAX_CONTEXT_TOKENS` задаёт окно модели `1c-buddy` для расчёта заполнения контекста и автосжатия. [Подключение к шлюзу](https://code.claude.com/docs/en/llm-gateway-connect#set-the-base-url-and-credential) · [Размер окна](https://code.claude.com/docs/en/model-config#correct-the-window-for-a-gateway-or-custom-model-id)

В обоих примерах `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1` включает передачу класса запроса и меток сжатия. Эти заголовки доступны с Claude Code 2.1.273. [Подсказки шлюзу](https://code.claude.com/docs/en/llm-gateway-protocol#gateway-hint-headers)

`CLAUDE_CODE_AUTO_MODE_SERVER=0` переводит проверки действий в Auto Mode на отдельные запросы классификатора через адрес шлюза в `ANTHROPIC_BASE_URL`. По умолчанию Claude Code может запрашивать серверную проверку в составе обычного модельного запроса к этому же адресу. [Серверная проверка в Auto Mode](https://code.claude.com/docs/en/permission-modes#server-side-classifier-review)

### CLI

Добавьте этот блок в личный `~/.claude/settings.json`. На Windows путь — `%USERPROFILE%\.claude\settings.json`. Запустите `claude` и проверьте адрес и источник ключа командой `/status`. [Настройки Claude Code](https://code.claude.com/docs/en/settings)

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://localhost:6002",
    "ANTHROPIC_AUTH_TOKEN": "<ключ шлюза>",
    "ANTHROPIC_MODEL": "1c-buddy",
    "ANTHROPIC_CUSTOM_MODEL_OPTION": "1c-buddy",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "1c-buddy",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "1c-buddy",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "1c-buddy",
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "384000",
    "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1",
    "CLAUDE_CODE_AUTO_MODE_SERVER": "0"
  }
}
```

`ANTHROPIC_MODEL` выбирает модель для сессии, а `ANTHROPIC_CUSTOM_MODEL_OPTION` добавляет её в меню `/model`. Переменные `ANTHROPIC_DEFAULT_*_MODEL` направляют соответствующие псевдонимы Claude Code на тот же ID шлюза. [Выбор модели и псевдонимы](https://code.claude.com/docs/en/model-config)

### Расширение VS Code

В палитре команд откройте **Preferences: Open User Settings (JSON)**. Укажите настройки в `claudeCode.environmentVariables`, затем выполните **Developer: Reload Window** и откройте новую сессию Claude Code. Расширение использует пользовательские настройки VS Code при проверке ключа перед запуском. [Настройка шлюза в расширении](https://code.claude.com/docs/en/llm-gateway-connect#vs-code-extension)

```json
{
  "claudeCode.environmentVariables": [
    { "name": "ANTHROPIC_BASE_URL", "value": "http://localhost:6002" },
    { "name": "ANTHROPIC_AUTH_TOKEN", "value": "<ключ шлюза>" },
    { "name": "ANTHROPIC_MODEL", "value": "1c-buddy" },
    { "name": "ANTHROPIC_CUSTOM_MODEL_OPTION", "value": "1c-buddy" },
    { "name": "ANTHROPIC_DEFAULT_OPUS_MODEL", "value": "1c-buddy" },
    { "name": "ANTHROPIC_DEFAULT_SONNET_MODEL", "value": "1c-buddy" },
    { "name": "ANTHROPIC_DEFAULT_HAIKU_MODEL", "value": "1c-buddy" },
    { "name": "CLAUDE_CODE_MAX_CONTEXT_TOKENS", "value": "384000" },
    { "name": "CLAUDE_CODE_GATEWAY_HINT_HEADERS", "value": "1" },
    { "name": "CLAUDE_CODE_AUTO_MODE_SERVER", "value": "0" }
  ]
}
```

Для раскрытия размышлений добавьте `"showThinkingSummaries": true` в верхний уровень `~/.claude/settings.json` и перезагрузите окно VS Code. [Размышления в VS Code](https://code.claude.com/docs/en/vs-code#prompt-box)

## ZCode

1. Откройте **Model settings → Add provider → Create custom provider**.
2. Назовите провайдер **1C Buddy**. Для примера выберите **Responses**, укажите Base URL `http://localhost:6002/v1` и вставьте ключ шлюза. Варианты **Chat Completions** и **Anthropic Messages** используют адреса из таблицы.
3. Нажмите **Add model** и введите Model ID `1c-buddy`. Откройте настройки модели кнопкой с карандашом, задайте **Context window** равным `384000` и выберите **Text** в **Input types**. В режиме Smart configuration значение окна можно задать отдельно.
4. Включите провайдер, нажмите **Test model** и выберите модель **1C Buddy / 1c-buddy** в чате. [Настройка провайдера и модели в ZCode](https://zcode.z.ai/en/docs/configuration)

Ниже пример личного файла `~/.zcode/v2/provider_config.json` с одним пользовательским провайдером Responses. Если в файле уже настроены провайдеры, добавьте записи из примера в соответствующие массивы. Для других протоколов укажите `config.api.type` равным `openai-chat-completions` или `anthropic-messages` и подставьте соответствующий `baseUrl`. [Формат файла ZCode](https://zcode.z.ai/en/docs/configuration#editing-the-config-file)

```json
{
  "schemaVersion": 1,
  "config": {
    "providerConfigRules": {
      "providerRules": [
        {
          "providerId": "1c-buddy",
          "providerName": "1C Buddy",
          "enabled": true,
          "config": {
            "group": "standard-personal",
            "access": { "type": "api-key", "apiKey": "<ключ шлюза>" },
            "api": { "type": "openai-responses", "baseUrl": "http://localhost:6002/v1" },
            "personalModelIds": ["1c-buddy"],
            "modelOrder": ["1c-buddy"]
          }
        }
      ]
    },
    "modelConfigRules": {
      "providerModelRules": [
        {
          "providerId": "1c-buddy",
          "modelId": "1c-buddy",
          "config": { "properties": { "contextWindow": 384000 } }
        }
      ],
      "manualProviderModelRules": []
    }
  }
}
```

## DeepSeek Harness

### Пользовательский провайдер

1. Откройте **Settings → Models → Add model provider → Custom model API**.
2. Введите **Provider ID** `1c-buddy`, **Display name** `1C Buddy` и ключ шлюза в **API key**. Выберите **API protocol** и укажите соответствующий **Base URL**.

   | API protocol | Base URL | Значение `api` в файле |
   |---|---|---|
   | OpenAI Responses | `http://localhost:6002/v1` | `openai-responses` |
   | OpenAI Chat Completions | `http://localhost:6002/v1` | `openai-completions` |
   | Anthropic Messages | `http://localhost:6002` | `anthropic-messages` |

3. В **Models** добавьте Model ID `1c-buddy`. Раскройте **Model options**, задайте **Context window** равным `384000` и оставьте **Text** в **Input types**. Сохраните провайдер и выберите эту модель в новом чате. Если автообнаружение не показало модель, введите ID вручную. [Пользовательские провайдеры Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/guide/providers.md#add-a-custom-model-api)

В активном `cordis.patch.yml` добавьте запись `1c-buddy` в `config.providers` строки `llm-pi-ai`. Файл профиля можно открыть через **Settings → Open configuration file**. В примере для OpenAI Responses ключ берётся из переменной `ONEC_BUDDY_API_KEY` процесса Harness. При запуске из PowerShell задайте `$env:ONEC_BUDDY_API_KEY = '<ключ шлюза>'` в той же сессии, в которой запускаете Harness. При настройке через интерфейс ключ вводится в поле **API key**. [Формат конфигурации Harness](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/guide/providers.md#advanced-configuration)

```yaml
- id: llm-pi-ai
  config:
    providers:
      1c-buddy:
        displayName: "1C Buddy"
        api: openai-responses
        baseURL: http://localhost:6002/v1
        apiKeyEnv: ONEC_BUDDY_API_KEY
        models:
          - id: 1c-buddy
            name: "1C Buddy"
            contextWindow: 384000
```

### Встроенный провайдер DeepSeek

Провайдер `deepseek-official` подключается по **Anthropic Messages**. В **Settings → Models** откройте настройки карточки **DeepSeek API**, укажите **Base URL** `http://localhost:6002` и сохраните ключ шлюза. В **Models** задайте собственный список с Model ID `1c-buddy` и укажите **Context window** `384000` для этой модели. Затем выберите её в новом чате. Встроенный маршрут отправляет собственные заголовки сессии Harness, которые шлюз использует для привязки беседы. [Настройки DeepSeek API](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/guide/providers.md#configure-deepseek) · [Поля встроенного провайдера](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/llm/llm-deepseek-api-key/README.md#use-this-package)

Те же параметры можно задать в `cordis.patch.yml` через строку `llm-deepseek`. В этом примере ключ также берётся из окружения процесса Harness.

```yaml
- id: llm-deepseek
  config:
    baseURL: http://localhost:6002
    apiKeyEnv: ONEC_BUDDY_API_KEY
    models:
      - id: 1c-buddy
        name: "1C Buddy"
        contextWindow: 384000
```

## Kilo Code

1. В расширении VS Code откройте **Settings → Providers → Custom provider**. Введите **Provider ID** `1c-buddy` и **Display name** `1C Buddy`.
2. Выберите **Provider API** и укажите **Base URL** `http://localhost:6002/v1`. Вставьте ключ шлюза в **API key**, затем добавьте **Model ID** `1c-buddy` и сохраните провайдер.

   | Provider API | Протокол | `npm` в файле |
   |---|---|---|
   | OpenAI Compatible | OpenAI Chat Completions | `@ai-sdk/openai-compatible` |
   | OpenAI Responses | OpenAI Responses | `@ai-sdk/openai` |
   | Anthropic Messages | Anthropic Messages | `@ai-sdk/anthropic` |

3. Для окна контекста задайте `provider.<ID провайдера>.models.<ID модели>.limit.context` в файле `kilo.jsonc`. Выберите **1C Buddy / 1c-buddy** в списке моделей. [Пользовательские модели Kilo Code](https://kilo.ai/docs/code-with-ai/agents/custom-models)

Пример для OpenAI Compatible в личном `~/.config/kilo/kilo.jsonc`, на Windows — `%USERPROFILE%\.config\kilo\kilo.jsonc`. Этот файл используют и CLI, и расширение VS Code. `tool_call` отмечает поддержку вызовов инструментов. При `limit.output: 0` Kilo Code применяет свой стандартный предел ответа. [Расположение файла](https://kilo.ai/docs/getting-started/settings#config-file-locations) · [Лимиты модели](https://kilo.ai/docs/code-with-ai/agents/custom-models#token-limits-limit)

```json
{
  "model": "1c-buddy/1c-buddy",
  "small_model": "1c-buddy/1c-buddy",
  "provider": {
    "1c-buddy": {
      "name": "1C Buddy",
      "npm": "@ai-sdk/openai-compatible",
      "options": {
        "baseURL": "http://localhost:6002/v1",
        "apiKey": "<ключ шлюза>"
      },
      "models": {
        "1c-buddy": {
          "name": "1C Buddy",
          "tool_call": true,
          "limit": { "context": 384000, "output": 0 }
        }
      }
    }
  }
}
```

Для другого протокола замените `npm` значением из таблицы в этом разделе. Параметр `small_model` направляет короткие служебные запросы на тот же провайдер. [Параметры конфигурации Kilo Code](https://github.com/Kilo-Org/kilocode/blob/v7.8.40/packages/core/src/v1/config/config.ts)

## Проверка подключения

Проверьте доступ к шлюзу и ID модели из PowerShell. Команда читает список моделей.

```powershell
$gatewayHeaders = @{ Authorization = 'Bearer <ключ шлюза>' }
$gatewayModels = Invoke-RestMethod -Uri 'http://localhost:6002/v1/models' -Headers $gatewayHeaders
$gatewayModels.data.id
```

Затем выберите модель в агенте и отправьте короткий запрос, например «Покажи пример вызова `ЗначениеЗаполнено` в BSL». При `401` сверьте введённый ключ с `OPENAI_COMPAT_API_KEY`. При `404` сверьте режим шлюза, протокол и Base URL с таблицей.
