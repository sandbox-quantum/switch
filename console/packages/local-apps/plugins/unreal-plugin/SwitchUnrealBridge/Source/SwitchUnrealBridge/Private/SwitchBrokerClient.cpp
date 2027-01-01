#include "SwitchBrokerClient.h"
#include "SwitchToolDispatcher.h"
#include "SwitchUnrealBridgeModule.h"

#include "Async/Async.h"
#include "Dom/JsonObject.h"
#include "Editor.h"
#include "HAL/PlatformMisc.h"
#include "HAL/PlatformProcess.h"
#include "Misc/EngineVersion.h"
#include "Misc/FileHelper.h"
#include "Misc/Guid.h"
#include "Misc/Paths.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "WebSocketsModule.h"

DEFINE_LOG_CATEGORY_STATIC(LogSwitchBrokerClient, Log, All);

FSwitchBrokerClient::FSwitchBrokerClient()
    : InstanceId(FString::Printf(TEXT("unreal-%u-%s"),
          FPlatformProcess::GetCurrentProcessId(),
          *FGuid::NewGuid().ToString(EGuidFormats::Digits).Left(6).ToLower()))
    , Dispatcher(MakeUnique<FSwitchToolDispatcher>())
{
}

FSwitchBrokerClient::~FSwitchBrokerClient()
{
    Stop();
}

void FSwitchBrokerClient::Start()
{
    if (bRunning)
    {
        return;
    }

    bRunning = true;
    NextReconnectTime = 0.0;

    FModuleManager::Get().LoadModuleChecked<FWebSocketsModule>(TEXT("WebSockets"));

    MapOpenedHandle = FEditorDelegates::OnMapOpened.AddLambda([this](const FString&, bool)
    {
        NotifyStateChanged();
    });

    TickerHandle = FTSTicker::GetCoreTicker().AddTicker(
        FTickerDelegate::CreateRaw(this, &FSwitchBrokerClient::TickReconnect),
        1.0f);
}

void FSwitchBrokerClient::Stop()
{
    *AliveFlag = false;
    bRunning = false;

    for (FTSTicker::FDelegateHandle& Handle : PendingToolTickers)
    {
        if (Handle.IsValid())
        {
            FTSTicker::GetCoreTicker().RemoveTicker(Handle);
        }
    }
    PendingToolTickers.Reset();

    if (TickerHandle.IsValid())
    {
        FTSTicker::GetCoreTicker().RemoveTicker(TickerHandle);
        TickerHandle.Reset();
    }

    if (MapOpenedHandle.IsValid())
    {
        FEditorDelegates::OnMapOpened.Remove(MapOpenedHandle);
        MapOpenedHandle.Reset();
    }

    if (Socket.IsValid())
    {
        Socket->Close();
        Socket.Reset();
    }

#if WITH_SWITCH_FAB_TOOLSET
    PendingFabCalls.Empty();
#endif

    bConnected = false;
    bConnecting = false;
}

TArray<FString> FSwitchBrokerClient::CandidateDiscoveryPaths() const
{
    TArray<FString> Out;

    FString EnvPath = FPlatformMisc::GetEnvironmentVariable(TEXT("SWITCH_LOCAL_BROKER_FILE"));
    if (!EnvPath.IsEmpty())
    {
        Out.Add(EnvPath);
    }

#if PLATFORM_MAC
    const FString Home = FPlatformMisc::GetEnvironmentVariable(TEXT("HOME"));
    const FString Base = FPaths::Combine(Home, TEXT("Library/Application Support"));
    Out.Add(FPaths::Combine(Base, TEXT("switchdash/local-broker.json")));
    Out.Add(FPaths::Combine(Base, TEXT("switchdash-dev/local-broker.json")));
#elif PLATFORM_WINDOWS
    const FString AppData = FPlatformMisc::GetEnvironmentVariable(TEXT("APPDATA"));
    Out.Add(FPaths::Combine(AppData, TEXT("switchdash/local-broker.json")));
    Out.Add(FPaths::Combine(AppData, TEXT("switchdash-dev/local-broker.json")));
#else
    const FString Xdg = FPlatformMisc::GetEnvironmentVariable(TEXT("XDG_CONFIG_HOME"));
    const FString Base = Xdg.IsEmpty()
        ? FPaths::Combine(FPlatformMisc::GetEnvironmentVariable(TEXT("HOME")), TEXT(".config"))
        : Xdg;
    Out.Add(FPaths::Combine(Base, TEXT("switchdash/local-broker.json")));
    Out.Add(FPaths::Combine(Base, TEXT("switchdash-dev/local-broker.json")));
#endif

    return Out;
}

bool FSwitchBrokerClient::TryReadDiscovery(FBrokerDiscovery& OutDiscovery) const
{
    for (const FString& Path : CandidateDiscoveryPaths())
    {
        FString Content;
        if (!FFileHelper::LoadFileToString(Content, *Path))
        {
            continue;
        }

        TSharedPtr<FJsonObject> Root;
        TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Content);
        if (!FJsonSerializer::Deserialize(Reader, Root) || !Root.IsValid())
        {
            continue;
        }

        int32 Port = 0;
        FString Token;
        if (Root->TryGetNumberField(TEXT("port"), Port) &&
            Root->TryGetStringField(TEXT("token"), Token) &&
            Port > 0 && !Token.IsEmpty())
        {
            OutDiscovery.Port = Port;
            OutDiscovery.Token = Token;
            return true;
        }
    }
    return false;
}

bool FSwitchBrokerClient::TickReconnect(float DeltaTime)
{
    if (!bRunning)
    {
        return false;
    }

#if WITH_SWITCH_FAB_TOOLSET
    TickPendingFabCalls();
#endif

    if (bConnected || bConnecting)
    {
        return true;
    }

    const double Now = FPlatformTime::Seconds();
    if (Now < NextReconnectTime)
    {
        return true;
    }

    FBrokerDiscovery Discovery;
    if (TryReadDiscovery(Discovery))
    {
        Connect(Discovery);
    }
    else
    {
        NextReconnectTime = Now + 3.0;
    }

    return true;
}

void FSwitchBrokerClient::Connect(const FBrokerDiscovery& Discovery)
{
    bConnecting = true;
    const FString Url = FString::Printf(
        TEXT("ws://127.0.0.1:%d/?token=%s"),
        Discovery.Port,
        *Discovery.Token);

    Socket = FWebSocketsModule::Get().CreateWebSocket(Url);

    Socket->OnConnected().AddLambda([this]()
    {
        bConnecting = false;
        bConnected = true;
        UE_LOG(LogSwitchBrokerClient, Log, TEXT("Connected to Switch Console Local Tool Broker."));
        SendRegister();
    });

    Socket->OnConnectionError().AddLambda([this](const FString& Error)
    {
        bConnecting = false;
        bConnected = false;
        NextReconnectTime = FPlatformTime::Seconds() + 3.0;
        UE_LOG(LogSwitchBrokerClient, Warning, TEXT("Switch Console broker connection error: %s"), *Error);
    });

    Socket->OnClosed().AddLambda([this](int32 StatusCode, const FString& Reason, bool bWasClean)
    {
        bConnecting = false;
        bConnected = false;
        NextReconnectTime = FPlatformTime::Seconds() + 2.0;
        UE_LOG(LogSwitchBrokerClient, Log, TEXT("Switch Console broker connection closed (%d): %s"), StatusCode, *Reason);
    });

    Socket->OnMessage().AddLambda([this](const FString& Message)
    {
        HandleIncomingMessage(Message);
    });

    Socket->Connect();
}

void FSwitchBrokerClient::SendRegister()
{
    const FString ProjectFile = FPaths::ConvertRelativePathToFull(FPaths::GetProjectFilePath());
    const FString EngineVersion = FEngineVersion::Current().ToString(EVersionComponent::Patch);

    TSharedRef<FJsonObject> Params = MakeShared<FJsonObject>();
    Params->SetStringField(TEXT("instanceId"), InstanceId);
    Params->SetStringField(TEXT("app"), TEXT("unreal"));
    Params->SetStringField(TEXT("appVersion"), EngineVersion);
    Params->SetStringField(TEXT("pluginVersion"), FSwitchUnrealBridgeModule::PluginVersion);
    Params->SetNumberField(TEXT("protocolVersion"), FSwitchUnrealBridgeModule::ProtocolVersion);
    Params->SetNumberField(TEXT("pid"), static_cast<double>(FPlatformProcess::GetCurrentProcessId()));
    Params->SetStringField(TEXT("mode"), IsRunningCommandlet() ? TEXT("headless") : TEXT("gui"));
    Params->SetStringField(TEXT("projectPath"), ProjectFile);
    Params->SetStringField(TEXT("projectName"), FPaths::GetCleanFilename(ProjectFile));

    TArray<TSharedPtr<FJsonValue>> Caps;
    Caps.Add(MakeShared<FJsonValueString>(TEXT("viewport_capture")));
    Caps.Add(MakeShared<FJsonValueString>(TEXT("undo_transactions")));
    Caps.Add(MakeShared<FJsonValueString>(TEXT("python_exec")));
    Caps.Add(MakeShared<FJsonValueString>(TEXT("pie_control")));
    Params->SetArrayField(TEXT("capabilities"), Caps);

    TSharedRef<FJsonObject> Envelope = MakeShared<FJsonObject>();
    Envelope->SetStringField(TEXT("jsonrpc"), TEXT("2.0"));
    Envelope->SetStringField(TEXT("method"), TEXT("bridge.register"));
    Envelope->SetObjectField(TEXT("params"), Params);
    SendJson(Envelope);
}

void FSwitchBrokerClient::NotifyStateChanged()
{
    if (!bConnected)
    {
        return;
    }

    const FString ProjectFile = FPaths::ConvertRelativePathToFull(FPaths::GetProjectFilePath());
    TSharedRef<FJsonObject> Params = MakeShared<FJsonObject>();
    Params->SetStringField(TEXT("instanceId"), InstanceId);
    Params->SetStringField(TEXT("projectPath"), ProjectFile);
    Params->SetStringField(TEXT("projectName"), FPaths::GetCleanFilename(ProjectFile));
    Params->SetBoolField(TEXT("busy"), GEditor && GEditor->PlayWorld != nullptr);

    TSharedRef<FJsonObject> Envelope = MakeShared<FJsonObject>();
    Envelope->SetStringField(TEXT("jsonrpc"), TEXT("2.0"));
    Envelope->SetStringField(TEXT("method"), TEXT("bridge.state_changed"));
    Envelope->SetObjectField(TEXT("params"), Params);
    SendJson(Envelope);
}

void FSwitchBrokerClient::SendJson(const TSharedRef<FJsonObject>& Obj)
{
    if (!Socket.IsValid() || !Socket->IsConnected())
    {
        return;
    }

    FString Serialized;
    TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&Serialized);
    if (FJsonSerializer::Serialize(Obj, Writer))
    {
        Socket->Send(Serialized);
    }
}

void FSwitchBrokerClient::SendToolResponse(const FString& RequestId, const TSharedRef<FJsonObject>& Result)
{
    TSharedRef<FJsonObject> Response = MakeShared<FJsonObject>();
    Response->SetStringField(TEXT("jsonrpc"), TEXT("2.0"));
    Response->SetStringField(TEXT("id"), RequestId);
    Response->SetObjectField(TEXT("result"), Result);
    SendJson(Response);
}

#if WITH_SWITCH_FAB_TOOLSET
void FSwitchBrokerClient::TickPendingFabCalls()
{
    if (PendingFabCalls.IsEmpty())
    {
        return;
    }

    if (!bConnected)
    {
        // The broker that asked is gone; its requests die with the connection.
        PendingFabCalls.Empty();
        return;
    }

    const double Now = FPlatformTime::Seconds();
    for (int32 Index = PendingFabCalls.Num() - 1; Index >= 0; --Index)
    {
        FPendingFabCall& Pending = PendingFabCalls[Index];
        UAsyncFunctionResultString* AsyncResult = Pending.Result.Get();
        const bool bDone = AsyncResult && AsyncResult->bIsComplete;
        const bool bTimedOut = !bDone && (Now - Pending.StartTime > 300.0);
        if (!bDone && !bTimedOut)
        {
            continue;
        }

        // Mirrors the dispatcher's MakeOk/MakeError result shape.
        TSharedRef<FJsonObject> Result = MakeShared<FJsonObject>();
        if (bTimedOut)
        {
            Result->SetBoolField(TEXT("ok"), false);
            Result->SetStringField(TEXT("errorCode"), TEXT("FAB_TIMEOUT"));
            Result->SetStringField(
                TEXT("errorMessage"), TEXT("The Fab call did not complete within 300 seconds."));
        }
        else if (!AsyncResult->Error.IsEmpty())
        {
            Result->SetBoolField(TEXT("ok"), false);
            Result->SetStringField(TEXT("errorCode"), TEXT("FAB_ERROR"));
            Result->SetStringField(TEXT("errorMessage"), AsyncResult->Error);
        }
        else
        {
            Result->SetBoolField(TEXT("ok"), true);
            TSharedPtr<FJsonObject> Data;
            TSharedRef<TJsonReader<>> ValueReader = TJsonReaderFactory<>::Create(AsyncResult->Value);
            if (FJsonSerializer::Deserialize(ValueReader, Data) && Data.IsValid())
            {
                Result->SetObjectField(TEXT("data"), Data);
            }
            else
            {
                TSharedRef<FJsonObject> Fallback = MakeShared<FJsonObject>();
                Fallback->SetStringField(TEXT("result"), AsyncResult->Value);
                Result->SetObjectField(TEXT("data"), Fallback);
            }
        }

        SendToolResponse(Pending.RequestId, Result);
        PendingFabCalls.RemoveAtSwap(Index);
    }
}
#endif

void FSwitchBrokerClient::HandleIncomingMessage(const FString& Message)
{
    TSharedPtr<FJsonObject> Root;
    TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Message);
    if (!FJsonSerializer::Deserialize(Reader, Root) || !Root.IsValid())
    {
        return;
    }

    FString Method;
    FString RequestId;
    if (!Root->TryGetStringField(TEXT("method"), Method) ||
        Method != TEXT("tool.call") ||
        !Root->TryGetStringField(TEXT("id"), RequestId))
    {
        return;
    }

    const TSharedPtr<FJsonObject>* ParamsPtr = nullptr;
    if (!Root->TryGetObjectField(TEXT("params"), ParamsPtr) || !ParamsPtr || !ParamsPtr->IsValid())
    {
        return;
    }

    TSharedRef<FJsonObject> ParamsCopy = (*ParamsPtr).ToSharedRef();
    TSharedRef<TAtomic<bool>> LocalAlive = AliveFlag;
    // Dispatch from a one-shot ticker, not an AsyncTask: tool handlers run
    // synchronous work that pumps the GameThread task queue (Interchange
    // import does), and pumping it from inside a task on that queue trips
    // the task graph's recursion guard and crashes the editor.
    FTSTicker::FDelegateHandle Handle = FTSTicker::GetCoreTicker().AddTicker(
        FTickerDelegate::CreateLambda([this, LocalAlive, RequestId, ParamsCopy](float)
        {
            if (!(*LocalAlive) || !bRunning || !Dispatcher.IsValid())
            {
                return false;
            }

            // Fab tools complete asynchronously on later ticks; everything
            // else is answered synchronously by the dispatcher.
            TSharedPtr<FJsonObject> Immediate;
            UAsyncFunctionResultString* FabResult = Dispatcher->TryStartFabCall(ParamsCopy, Immediate);
#if WITH_SWITCH_FAB_TOOLSET
            if (FabResult)
            {
                PendingFabCalls.Add(FPendingFabCall{
                    RequestId,
                    TStrongObjectPtr<UAsyncFunctionResultString>(FabResult),
                    FPlatformTime::Seconds()});
                return false;
            }
#else
            (void)FabResult;
#endif

            TSharedRef<FJsonObject> Result = Immediate.IsValid()
                ? Immediate.ToSharedRef()
                : Dispatcher->Dispatch(ParamsCopy);
            SendToolResponse(RequestId, Result);
            return false;
        }));
    PendingToolTickers.Add(Handle);
}
