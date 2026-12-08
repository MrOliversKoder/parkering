import os

from waitress import serve

from parkering import create_app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"Parkering kjører på port {port}")
    serve(create_app(), host="0.0.0.0", port=port, threads=8,
          max_request_body_size=20 * 1024 * 1024)
