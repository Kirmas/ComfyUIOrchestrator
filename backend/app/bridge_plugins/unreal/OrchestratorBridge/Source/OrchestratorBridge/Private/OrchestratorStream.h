#pragma once

#include "CoreMinimal.h"

/**
 * Live View's live stream of the editor via Epic's Pixel Streaming 2 (Full Editor or Level Editor
 * Viewport + the embedded C++ signalling/web server).
 *
 * Only what THIS plugin started is ever stopped -- a stream the person switched on by hand in the
 * Pixel Streaming toolbar is left alone.
 *
 * Game thread only.
 */
namespace OrchestratorStream
{
	struct FState
	{
		bool bActive = false;
		/** "full", "level", or empty when not streaming. */
		FString Mode;
		/** Viewer HTTP port of the embedded signalling/web server. */
		int32 Port = 0;
	};

	using FDone = TFunction<void(bool bOk, const FString& Error)>;

	/** True if Pixel Streaming 2 was compiled in and its editor module is loaded in a real editor session. */
	bool IsAvailable();

	FState GetState();

	/** Start (or switch) streaming ("level" = Level Editor Viewport, anything else = Full Editor). */
	void Start(const FString& Mode, FDone OnDone);

	/** Stop what this plugin started (leaves manually started streams alone). */
	void Stop();

	/** Immediate cleanup on module/editor shutdown. */
	void Shutdown();
}
