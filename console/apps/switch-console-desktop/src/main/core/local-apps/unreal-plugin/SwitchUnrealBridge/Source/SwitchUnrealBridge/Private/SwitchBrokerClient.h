#pragma once

#include "CoreMinimal.h"
#include "AsyncFunctionResult/AsyncFunctionResultString.h"
#include "Containers/Ticker.h"
#include "IWebSocket.h"

class FSwitchToolDispatcher;

/**
 * Manages the loopback WebSocket connection from Unreal Editor to Switch Console's
 * Local Tool Broker using UE's built-in WebSockets and Json modules.
 */
class FSwitchBrokerClient
{
public:
    FSwitchBrokerClient();
    ~FSwitchBrokerClient();

    void Start();
    void Stop();

    bool IsConnected() const { return bConnected; }
    void NotifyStateChanged();

private:
    struct FBrokerDiscovery
    {
        int32 Port = 0;
        FString Token;
    };

    bool TryReadDiscovery(FBrokerDiscovery& OutDiscovery) const;
    TArray<FString> CandidateDiscoveryPaths() const;
    bool TickReconnect(float DeltaTime);
    void Connect(const FBrokerDiscovery& Discovery);
    void SendRegister();
    void SendJson(const TSharedRef<FJsonObject>& Obj);
    void SendToolResponse(const FString& RequestId, const TSharedRef<FJsonObject>& Result);
    void TickPendingFabCalls();
    void HandleIncomingMessage(const FString& Message);

    // A Fab tool call started on the dispatcher, answered when its async
    // result completes (polled from the ticker) or times out.
    struct FPendingFabCall
    {
        FString RequestId;
        TStrongObjectPtr<UAsyncFunctionResultString> Result;
        double StartTime = 0.0;
    };
    TArray<FPendingFabCall> PendingFabCalls;

    FString InstanceId;
    TSharedPtr<IWebSocket> Socket;
    TUniquePtr<FSwitchToolDispatcher> Dispatcher;
    FTSTicker::FDelegateHandle TickerHandle;
    FDelegateHandle MapOpenedHandle;
    bool bRunning = false;
    bool bConnected = false;
    bool bConnecting = false;
    double NextReconnectTime = 0.0;
};
