from src.scanner.scanner import SovereignScanner

if __name__ == "__main__":
    print("🚀 Booting Sovereign Scanner Microservice...")
    scanner = SovereignScanner()
    try:
        scanner.start()
    except KeyboardInterrupt:
        print("\nSovereign Scanner shutting down cleanly...")
