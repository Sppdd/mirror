import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';
import 'package:flutter/material.dart';
import 'package:camera/camera.dart';
import 'package:web_socket_channel/web_socket_channel.dart';
import 'package:permission_handler/permission_handler.dart';

List<CameraDescription> cameras = [];

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  cameras = await availableCameras();
  runApp(const MirrorApp());
}

class MirrorApp extends StatelessWidget {
  const MirrorApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Mirror - Autism Support',
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: Colors.teal),
        useMaterial3: true,
      ),
      home: const InteractionScreen(),
    );
  }
}

class InteractionScreen extends StatefulWidget {
  const InteractionScreen({super.key});

  @override
  State<InteractionScreen> createState() => _InteractionScreenState();
}

class _InteractionScreenState extends State<InteractionScreen> {
  CameraController? _cameraController;
  WebSocketChannel? _channel;
  bool _isStreaming = false;
  String _geminiResponse = "Waiting for interaction...";
  Timer? _frameTimer;

  @override
  void initState() {
    super.initState();
    _initializeCameraAndWebsocket();
  }

  Future<void> _initializeCameraAndWebsocket() async {
    await [Permission.camera, Permission.microphone].request();

    // Initialize front camera (or first available)
    var frontCamera = cameras.firstWhere(
      (c) => c.lensDirection == CameraLensDirection.front,
      orElse: () => cameras.first,
    );

    _cameraController = CameraController(
      frontCamera,
      ResolutionPreset.low,
      enableAudio: false, // For simplicity we start without streaming audio, focusing on video
    );

    await _cameraController!.initialize();
    if (mounted) setState(() {});
  }

  void _connectWebSocket() {
    // Connect to FastAPI server; assume localhost (or 10.0.2.2 for Android emu)
    _channel = WebSocketChannel.connect(
      Uri.parse('ws://localhost:8000/ws/interact'),
    );

    _channel!.stream.listen((message) {
      final data = jsonDecode(message);
      // Look for serverContent from Gemini
      if (data != null && data['serverContent'] != null) {
        final serverContent = data['serverContent'];
        if (serverContent['modelTurn'] != null) {
          final parts = serverContent['modelTurn']['parts'];
          if (parts != null && parts.isNotEmpty) {
            final text = parts[0]['text'];
            if (text != null) {
              setState(() {
                _geminiResponse = text;
              });
            }
          }
        }
      }
    }, onError: (error) {
      print("WebSocket error: $error");
    });
  }

  void _startStreaming() {
    if (_cameraController == null || !_cameraController!.value.isInitialized) return;
    
    _connectWebSocket();
    setState(() {
      _isStreaming = true;
      _geminiResponse = "Streaming to Mirror...";
    });

    // Capture and send a frame every 1 seconds to avoid overwhelming the server
    _frameTimer = Timer.periodic(const Duration(seconds: 1), (timer) async {
      if (!_isStreaming) {
        timer.cancel();
        return;
      }
      try {
        final image = await _cameraController!.takePicture();
        final bytes = await image.readAsBytes();
        final base64Image = base64Encode(bytes);

        // Construct message matching valid genai input (using realtimeInput for media chunks)
        final payload = {
          "realtimeInput": {
            "mediaChunks": [
              {
                "mimeType": "image/jpeg",
                "data": base64Image,
              }
            ]
          }
        };
        _channel?.sink.add(jsonEncode(payload));
      } catch (e) {
        print("Error capturing frame: $e");
      }
    });
  }

  void _stopStreaming() {
    setState(() {
      _isStreaming = false;
      _geminiResponse = "Interaction paused.";
    });
    _frameTimer?.cancel();
    _channel?.sink.close();
  }

  @override
  void dispose() {
    _frameTimer?.cancel();
    _cameraController?.dispose();
    _channel?.sink.close();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    if (_cameraController == null || !_cameraController!.value.isInitialized) {
      return const Scaffold(body: Center(child: CircularProgressIndicator()));
    }

    return Scaffold(
      appBar: AppBar(
        title: const Text('Mirror NET Assist'),
        backgroundColor: Theme.of(context).colorScheme.inversePrimary,
      ),
      body: Column(
        children: [
          Expanded(
            flex: 2,
            child: Container(
              margin: const EdgeInsets.all(16.0),
              decoration: BoxDecoration(
                borderRadius: BorderRadius.circular(16),
                border: Border.all(color: Colors.teal, width: 4),
              ),
              clipBehavior: Clip.hardEdge,
              child: CameraPreview(_cameraController!),
            ),
          ),
          Expanded(
            flex: 1,
            child: Container(
              padding: const EdgeInsets.all(24.0),
              width: double.infinity,
              decoration: BoxDecoration(
                color: Colors.teal.shade50,
                borderRadius: const BorderRadius.only(
                  topLeft: Radius.circular(30),
                  topRight: Radius.circular(30),
                ),
              ),
              child: Column(
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  Text(
                    _geminiResponse,
                    style: const TextStyle(
                      fontSize: 24,
                      fontWeight: FontWeight.bold,
                      color: Colors.teal,
                    ),
                    textAlign: TextAlign.center,
                  ),
                  const SizedBox(height: 20),
                  ElevatedButton.icon(
                    onPressed: _isStreaming ? _stopStreaming : _startStreaming,
                    icon: Icon(_isStreaming ? Icons.stop : Icons.play_arrow),
                    label: Text(_isStreaming ? 'Stop Interaction' : 'Start Interaction'),
                    style: ElevatedButton.styleFrom(
                      padding: const EdgeInsets.symmetric(horizontal: 32, vertical: 16),
                      textStyle: const TextStyle(fontSize: 20),
                    ),
                  ),
                ],
              ),
            ),
          )
        ],
      ),
    );
  }
}
